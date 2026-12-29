"""Заполнение списков редактора по метаданным 1С с учётом сохранённых полей."""

from collections.abc import Mapping, Sequence

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QComboBox

from .application.mapping import PERIOD_TYPES, _text
from .application.mapping_sample import _entity_title
from .domain.schema import (
    CATALOG_NAMES,
    PRICE_REGISTER_NAMES,
    ROLE_FIELDS,
    UNF_PRICES,
    UNF_SKU,
    Fields,
    unambiguous,
)
from .domain.settings import (
    SHELF_LIFE_UNITS as SHELF_LIFE_UNIT_VALUES,
)

SHELF_LIFE_UNITS = tuple(sorted(SHELF_LIFE_UNIT_VALUES))


def _selected(combo: QComboBox) -> str:
    value = combo.currentData()
    return value if isinstance(value, str) else ""


def _set_field_options(
    combo: QComboBox,
    fields: Fields,
    role: str,
    types: frozenset[str],
    current: str = "",
    *,
    preferred_names: Sequence[str] = (),
) -> None:
    options = sorted(name for name, kind in fields.items() if kind in types)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Выберите значение", "")
        for name in options:
            combo.addItem(name, name)
        preferred = _text(current)
        if preferred and preferred not in options:
            if preferred in fields:
                combo.addItem(
                    f"{preferred} — неподходящий тип {fields[preferred]}", preferred
                )
            else:
                combo.addItem(f"{preferred} — нет в источнике", preferred)
            combo.setCurrentIndex(combo.count() - 1)
        elif preferred:
            combo.setCurrentIndex(combo.findData(preferred))
        else:
            suggested = unambiguous(
                tuple(preferred_names) or ROLE_FIELDS[role], options
            )
            combo.setCurrentIndex(combo.findData(suggested) if suggested else 0)


def _set_entity_options(
    combo: QComboBox,
    names: Mapping[str, object],
    current: str = "",
    *,
    register: bool = False,
) -> None:
    options = sorted(names)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Выберите значение", "")
        for name in options:
            combo.addItem(_entity_title(name), name)
        preferred = _text(current)
        if preferred and preferred not in options:
            combo.addItem(f"{_entity_title(preferred)} — нет в метаданных", preferred)
            combo.setCurrentIndex(combo.count() - 1)
        elif preferred:
            combo.setCurrentIndex(combo.findData(preferred))
        else:
            if register:
                suggested = (
                    UNF_PRICES
                    if UNF_SKU in options and UNF_PRICES in options
                    else unambiguous(PRICE_REGISTER_NAMES, options)
                )
            else:
                suggested = unambiguous(CATALOG_NAMES, options)
            if not suggested and len(options) == 1:
                suggested = options[0]
            combo.setCurrentIndex(combo.findData(suggested) if suggested else 0)


def _set_period_options(combo: QComboBox, fields: Fields, current: str = "") -> None:
    options = sorted(name for name, kind in fields.items() if kind in PERIOD_TYPES)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Без периода", "")
        for name in options:
            combo.addItem(name, name)
        preferred = _text(current)
        if preferred and preferred not in options:
            combo.addItem(f"{preferred} — нет в источнике", preferred)
            combo.setCurrentIndex(combo.count() - 1)
        elif preferred:
            combo.setCurrentIndex(combo.findData(preferred))
        else:
            combo.setCurrentIndex(0)
