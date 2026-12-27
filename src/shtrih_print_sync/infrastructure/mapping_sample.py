from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from ..application.mapping_sample import SAMPLE_LIMIT, MappingSample, sample_sections
from ..domain.schema import UNF_PRICES, UNF_SKU, UNIT_CATALOG, Fields, PublishedSchema

if TYPE_CHECKING:
    from python_1c_odata import Infobase


def _sample_text(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"Поле «{key}» в сопоставлении должно быть строкой.")
    return value.strip()


async def _entity_metadata(
    infobase: Infobase, entity: str
) -> tuple[Fields, tuple[str, ...]]:
    try:
        metadata = await infobase.entity_type_for_set(entity)
    except KeyError:
        raise ValueError(f"В OData отсутствует набор «{entity}».") from None
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None
    fields: Fields = {}
    properties = getattr(metadata, "properties", ())
    for prop in properties:
        fields[prop.name] = prop.type
    keys_value = getattr(metadata, "keys", ())
    keys = tuple(str(key) for key in keys_value) if keys_value else ()
    if not fields:
        raise ValueError(f"{entity}: в метаданных OData нет полей.")
    return fields, keys


async def _sample_rows(
    infobase: Infobase,
    entity: str,
    keys: tuple[str, ...],
    mapped_fields: tuple[str, ...],
    top: int,
) -> tuple[dict[str, object], ...]:
    selected = tuple(dict.fromkeys((*keys, *mapped_fields)))
    orderby = tuple(keys) or mapped_fields[:1]
    page = await infobase.get(
        entity,
        select=selected,
        orderby=",".join(orderby),
        top=top,
    )
    if not isinstance(page, dict) or not isinstance(value := page.get("value"), list):
        raise ValueError(f"{entity}: некорректный ответ 1С.")
    rows: list[dict[str, object]] = []
    for raw in value[:top]:
        if not isinstance(raw, dict) or any(field not in raw for field in selected):
            raise ValueError(f"{entity}: 1С не вернула все запрошенные поля.")
        rows.append({field: raw[field] for field in mapped_fields})
    return tuple(rows)


async def sample_mapping(
    infobase: Infobase,
    mapping: Mapping[str, object],
    *,
    top: int = SAMPLE_LIMIT,
) -> MappingSample:
    """Прочитать до ``top`` первых строк только для проверки полей.

    Функция работает только на чтение через ``Infobase.get`` с ``select``,
    ``orderby`` и ``top``. Учётные данные и подключение она не создаёт.
    Справочник товаров и отдельный регистр цен показываются раздельными
    блоками: строки регистра не сопоставляются с товаром и видом цены без
    ассортимента.
    """
    if not isinstance(mapping, Mapping):
        raise ValueError("Сопоставление должно быть объектом.")
    if type(top) is not int or top < 1:
        raise ValueError("Количество строк для примера должно быть положительным.")
    limit = min(top, SAMPLE_LIMIT)

    entity = _sample_text(mapping, "entity")
    if not entity:
        raise ValueError("В сопоставлении не указан справочник товаров (entity).")
    catalog_fields, catalog_keys = await _entity_metadata(infobase, entity)
    schema = PublishedSchema({entity: catalog_fields}, {})
    if mapping.get("code_source"):
        schema.registers[UNF_SKU], _ = await _entity_metadata(infobase, UNF_SKU)
    raw_prices = mapping.get("prices")
    register = ""
    register_keys: tuple[str, ...] = ()
    if isinstance(raw_prices, Mapping) and (
        register := _sample_text(raw_prices, "entity")
    ):
        schema.registers[register], register_keys = await _entity_metadata(
            infobase, register
        )
        if register == UNF_PRICES:
            schema.catalogs[UNIT_CATALOG], _ = await _entity_metadata(
                infobase, UNIT_CATALOG
            )
    sections = []
    for section in sample_sections(mapping, schema):
        keys = catalog_keys if section.role == "entity" else register_keys
        rows = await _sample_rows(infobase, section.entity, keys, section.fields, limit)
        sections.append(replace(section, rows=rows))
    return MappingSample(tuple(sections))
