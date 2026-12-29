"""Проверка технических полей сопоставления по опубликованной схеме."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from ..domain.schema import (
    LINK,
    NUMBER_OR_TEXT,
    TEXT,
    UNF_CATALOG,
    UNF_PRICES,
    UNIT_CATALOG,
    Fields,
    PublishedSchema,
    missing_sku_fields,
)
from ..domain.settings import (
    UNF_DESCRIPTION_FIELD,
    UNF_SHELF_LIFE_FIELD,
    UNF_SHELF_LIFE_UNIT_FIELD,
)
from ..domain.validation import load_label_mapping

PERIOD_TYPES = frozenset({"Edm.DateTime", "Edm.DateTimeOffset"})
UNF_DEFAULT_DESCRIPTION_FIELD = UNF_DESCRIPTION_FIELD
UNF_DEFAULT_SHELF_LIFE_FIELD = UNF_SHELF_LIFE_FIELD
UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD = UNF_SHELF_LIFE_UNIT_FIELD
OPTIONAL_MAPPING_FIELDS = frozenset(
    {
        "description_field",
        "shelf_life_field",
        "shelf_life_unit_field",
        "shelf_life_unit",
    }
)
_DESCRIPTION_ROLE = "описание товара"
_SHELF_LIFE_ROLE = "срок годности"
_SHELF_LIFE_UNIT_ROLE = "единица срока годности"
_SHELF_LIFE_FIELD_TYPES = NUMBER_OR_TEXT
_SHELF_LIFE_UNIT_TYPES = TEXT

_PRICE_REGISTER_ROLES = (
    ("product_key", "ссылка на товар в ценах", LINK),
    ("value", "поле цены в наборе цен", NUMBER_OR_TEXT),
)
_GOODS_ROLES = {
    "name": ("название товара", TEXT),
    "plu": ("номер на весах (ПЛУ)", NUMBER_OR_TEXT),
    "code": ("код товара для этикетки", NUMBER_OR_TEXT),
    "price": ("цена за кг", NUMBER_OR_TEXT),
    "product_key": ("ключ товара в справочнике", LINK),
}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _role_problem(
    fields: Fields,
    entity: str,
    field: str,
    role: str,
    allowed: frozenset[str],
) -> str:
    if not field:
        return f"Выберите поле: {role}."
    if field not in fields:
        return (
            f"В наборе «{entity}» отсутствует поле «{field}» для роли «{role}». "
            "Обновите метаданные и выберите доступное поле."
        )
    kind = fields[field]
    if kind not in allowed:
        return f"Поле «{field}» для роли «{role}» имеет неподходящий тип {kind}."
    return ""


@dataclass(frozen=True)
class _OptionalSettings:
    description_mode: str = "auto"
    description_field: str = ""
    shelf_life_mode: str = "auto"
    shelf_life_field: str = ""
    shelf_life_unit_mode: str = ""
    shelf_life_unit_field: str = ""
    shelf_life_unit: str = ""


def _parse_optional_settings(
    mapping: Mapping[str, object], problems: list[str]
) -> _OptionalSettings:
    try:
        settings = load_label_mapping(mapping)
    except ValueError as error:
        problems.append(str(error))
        return _OptionalSettings()

    def mode(value: str | bool | None) -> str:
        if value is None:
            return "auto"
        return "disabled" if value is False else "custom"

    return _OptionalSettings(
        description_mode=mode(settings.description),
        description_field=_text(settings.description),
        shelf_life_mode=mode(settings.shelf_life),
        shelf_life_field=_text(settings.shelf_life),
        shelf_life_unit_mode="field"
        if settings.unit_field
        else "fixed"
        if settings.unit
        else "",
        shelf_life_unit_field=settings.unit_field or "",
        shelf_life_unit=settings.unit or "",
    )


def _optional_catalog_problems(
    fields: Fields, entity: str, settings: _OptionalSettings
) -> list[str]:
    problems: list[str] = []
    if settings.description_mode == "custom":
        if problem := _role_problem(
            fields,
            entity,
            settings.description_field,
            _DESCRIPTION_ROLE,
            TEXT,
        ):
            problems.append(problem)
    elif settings.description_mode == "auto" and entity == UNF_CATALOG:
        field = UNF_DEFAULT_DESCRIPTION_FIELD
        if field in fields and fields[field] not in TEXT:
            problems.append(
                f"Поле УНФ «{field}» для роли «{_DESCRIPTION_ROLE}» имеет "
                f"неподходящий тип {fields[field]}."
            )

    if settings.shelf_life_mode == "custom":
        if problem := _role_problem(
            fields,
            entity,
            settings.shelf_life_field,
            _SHELF_LIFE_ROLE,
            _SHELF_LIFE_FIELD_TYPES,
        ):
            problems.append(problem)
        if settings.shelf_life_unit_mode == "field":
            if problem := _role_problem(
                fields,
                entity,
                settings.shelf_life_unit_field,
                _SHELF_LIFE_UNIT_ROLE,
                _SHELF_LIFE_UNIT_TYPES,
            ):
                problems.append(problem)
    elif settings.shelf_life_mode == "auto" and entity == UNF_CATALOG:
        field = UNF_DEFAULT_SHELF_LIFE_FIELD
        unit = UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD
        if field in fields and unit in fields:
            if fields[field] not in _SHELF_LIFE_FIELD_TYPES:
                problems.append(
                    f"Поле УНФ «{field}» для роли «{_SHELF_LIFE_ROLE}» имеет "
                    f"неподходящий тип {fields[field]}."
                )
            if fields[unit] not in _SHELF_LIFE_UNIT_TYPES:
                problems.append(
                    f"Поле УНФ «{unit}» для роли «{_SHELF_LIFE_UNIT_ROLE}» имеет "
                    f"неподходящий тип {fields[unit]}."
                )
    return problems


def _optional_catalog_fields(
    fields: Fields, entity: str, settings: _OptionalSettings
) -> tuple[str, ...]:
    """Поля для выборки образца с учётом режимов auto/disabled/custom."""
    selected: list[str] = []
    if settings.description_mode == "custom":
        if settings.description_field:
            selected.append(settings.description_field)
    elif settings.description_mode == "auto" and entity == UNF_CATALOG:
        if UNF_DEFAULT_DESCRIPTION_FIELD in fields:
            selected.append(UNF_DEFAULT_DESCRIPTION_FIELD)

    if settings.shelf_life_mode == "custom":
        if settings.shelf_life_field:
            selected.append(settings.shelf_life_field)
        if settings.shelf_life_unit_mode == "field" and settings.shelf_life_unit_field:
            selected.append(settings.shelf_life_unit_field)
    elif settings.shelf_life_mode == "auto" and entity == UNF_CATALOG:
        defaults = (
            UNF_DEFAULT_SHELF_LIFE_FIELD,
            UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD,
        )
        if all(field in fields for field in defaults):
            selected.extend(defaults)
    return tuple(selected)


def _optional_canonical(settings: _OptionalSettings) -> dict[str, object]:
    result: dict[str, object] = {}
    if settings.description_mode == "disabled":
        result["description_field"] = False
    elif settings.description_mode == "custom":
        result["description_field"] = settings.description_field
    if settings.shelf_life_mode == "disabled":
        result["shelf_life_field"] = False
    elif settings.shelf_life_mode == "custom":
        result["shelf_life_field"] = settings.shelf_life_field
        if settings.shelf_life_unit_mode == "field":
            result["shelf_life_unit_field"] = settings.shelf_life_unit_field
        elif settings.shelf_life_unit_mode == "fixed":
            result["shelf_life_unit"] = settings.shelf_life_unit
    return result


def _mode_problems(
    problems: list[str],
    *,
    exchange_rule: str,
    code_source: str,
    plu: str,
    code: str,
) -> str:
    """Общие проверки режима ПЛУ/кода: SKU УНФ или правило обмена."""
    if exchange_rule:
        try:
            exchange_rule = str(UUID(exchange_rule))
        except ValueError:
            problems.append("Правило обмена УНФ: укажите идентификатор (UUID).")
        if code_source:
            problems.append("Выберите один источник ПЛУ: SKU или правило обмена УНФ.")
        if plu or code:
            problems.append("Правило обмена УНФ используется вместо полей ПЛУ и кода.")
    if code_source:
        if code_source != "unf_sku":
            problems.append("Для поля code_source допустимо значение unf_sku.")
        if plu or code:
            problems.append("Для SKU УНФ не указываются поля ПЛУ и кода.")
    return exchange_rule


def _catalog_fields(
    entity: str, schema: PublishedSchema, problems: list[str]
) -> Fields:
    fields: Fields = {}
    if not entity:
        problems.append("Выберите справочник товаров.")
    elif not schema.catalogs:
        problems.append(
            "В метаданных источника нет доступных справочников. Обновите метаданные."
        )
    elif entity not in schema.catalogs:
        problems.append(
            f"В метаданных источника не найден справочник «{entity}». "
            "Обновите метаданные и выберите доступный справочник."
        )
    else:
        fields = schema.catalogs[entity]
        if not fields:
            problems.append(f"В справочнике «{entity}» нет полей.")

    return fields


def _register_mapping(
    prices: Mapping[str, object], schema: PublishedSchema, problems: list[str]
) -> dict[str, object]:
    register = _text(prices.get("entity"))
    if not register:
        problems.append("Выберите набор цен.")
    elif not schema.registers:
        problems.append(
            "В метаданных источника нет доступных регистров цен. "
            "Обновите метаданные или выберите цену в карточке товара."
        )
    elif register not in schema.registers:
        problems.append(
            f"Регистр «{register}» отсутствует в метаданных источника. "
            "Обновите метаданные и выберите доступный набор цен."
        )
    else:
        price_fields = schema.registers[register]
        if problem := unf_price_problem(
            register, price_fields, schema.catalogs.get(UNIT_CATALOG)
        ):
            problems.append(problem)
        for key, role, allowed in _PRICE_REGISTER_ROLES:
            value = _text(prices.get(key))
            if problem := _role_problem(price_fields, register, value, role, allowed):
                problems.append(problem)
        period = _text(prices.get("period"))
        if "period" in prices and not period:
            problems.append("Выберите поле периода цены или отключите отбор по дате.")
        if period and (
            problem := _role_problem(
                price_fields,
                register,
                period,
                "период цены",
                PERIOD_TYPES,
            )
        ):
            problems.append(problem)
    prices_canon: dict[str, object] = {
        "entity": register,
        "product_key": _text(prices.get("product_key")),
        "value": _text(prices.get("value")),
    }
    period = _text(prices.get("period"))
    if period:
        prices_canon["period"] = period
    return prices_canon


def _problems_for_mapping(
    mapping: Mapping[str, object], schema: PublishedSchema
) -> tuple[list[str], dict[str, object]]:
    """Проверить сопоставление по схеме и вернуть ошибки и канон."""
    problems: list[str] = []
    source = _text(mapping.get("source"))
    if not source:
        problems.append("Не выбран источник 1С для сопоставления.")
    title = _text(mapping.get("title"))

    entity = _text(mapping.get("entity"))
    fields = _catalog_fields(entity, schema, problems)

    exchange_rule = _text(mapping.get("exchange_rule"))
    code_source = _text(mapping.get("code_source"))
    if "exchange_rule" in mapping and not exchange_rule:
        problems.append("Укажите идентификатор правила обмена УНФ (UUID).")
    if "code_source" in mapping and not code_source:
        problems.append("Для поля code_source допустимо значение unf_sku.")
    plu = _text(mapping.get("plu"))
    code = _text(mapping.get("code"))
    product_key = _text(mapping.get("product_key"))
    price = _text(mapping.get("price"))
    prices_raw = mapping.get("prices")
    prices: Mapping[str, object] | None = None
    if prices_raw is not None:
        if isinstance(prices_raw, Mapping):
            prices = prices_raw
        else:
            problems.append("Раздел «prices» должен быть объектом.")

    exchange_rule = _mode_problems(
        problems,
        exchange_rule=exchange_rule,
        code_source=code_source,
        plu=plu,
        code=code,
    )
    if code_source and (missing := missing_sku_fields(schema, entity, product_key)):
        problems.append(
            f"Для SKU УНФ в метаданных не хватает полей: {', '.join(missing)}. Обновите метаданные или выберите другие поля."
        )

    if fields:
        name = _text(mapping.get("name"))
        if name_problem := _role_problem(
            fields, entity, name, _GOODS_ROLES["name"][0], TEXT
        ):
            problems.append(name_problem)

        if not exchange_rule and not code_source:
            for role_key, value in (("plu", plu), ("code", code)):
                role, allowed = _GOODS_ROLES[role_key]
                if problem := _role_problem(fields, entity, value, role, allowed):
                    problems.append(problem)

    needs_product_key = bool(exchange_rule or code_source or prices is not None)
    if needs_product_key:
        if fields:
            role, allowed = _GOODS_ROLES["product_key"]
            if problem := _role_problem(fields, entity, product_key, role, allowed):
                problems.append(problem)
        elif not product_key:
            problems.append("Выберите ключ товара в справочнике.")

    prices_canon: dict[str, object] = {}
    if prices is not None:
        if price:
            problems.append("Выберите поле цены в товаре или отдельный набор цен.")
        prices_canon = _register_mapping(prices, schema, problems)
    elif prices_raw is None:
        if fields:
            role, allowed = _GOODS_ROLES["price"]
            if problem := _role_problem(fields, entity, price, role, allowed):
                problems.append(problem)
        elif not price:
            problems.append("Выберите поле цены в товаре.")

    optional = _parse_optional_settings(mapping, problems)
    if fields:
        problems.extend(_optional_catalog_problems(fields, entity, optional))

    technical: dict[str, object] = {}
    if entity:
        technical["entity"] = entity
    if not exchange_rule and not code_source:
        if plu:
            technical["plu"] = plu
        if code:
            technical["code"] = code
    if name_value := _text(mapping.get("name")):
        technical["name"] = name_value
    if price and prices is None:
        technical["price"] = price
    if needs_product_key and product_key:
        technical["product_key"] = product_key
    if code_source:
        technical["code_source"] = code_source
    if exchange_rule:
        technical["exchange_rule"] = exchange_rule
    technical.update(_optional_canonical(optional))
    canonical: dict[str, object] = {"source": source, "title": title, **technical}
    if prices is not None:
        canonical["prices"] = prices_canon
    return problems, canonical


def validate_mapping(
    mapping: Mapping[str, object], schema: PublishedSchema
) -> dict[str, object]:
    """Проверить каноническое сопоставление по уже прочитанной схеме.

    Возвращает очищенный словарь только с полями сопоставления. При
    отсутствующих или неподходящих полях выбрасывает ``ValueError`` с
    понятным описанием, какие поля нужно выбрать заново или обновить.
    """
    if not isinstance(mapping, Mapping):
        raise ValueError("Сопоставление должно быть объектом.")
    problems, canonical = _problems_for_mapping(mapping, schema)
    if problems:
        raise ValueError(" ".join(dict.fromkeys(problems)))
    return canonical


def unf_price_problem(entity: str, fields: Fields, units: Fields | None) -> str:
    if entity != UNF_PRICES:
        return ""
    for name, metadata, required in (
        (
            entity,
            fields,
            ("Характеристика_Key", "ЕдиницаИзмерения", "ЕдиницаИзмерения_Type"),
        ),
        (UNIT_CATALOG, units, ("Ref_Key", "Code")),
    ):
        if metadata is None:
            return f"Для проверки цены за килограмм опубликуйте {name}."
        if missing := [key for key in required if key not in metadata]:
            return f"{name}: для проверки цены за килограмм в OData отсутствуют поля: {', '.join(missing)}."
    return ""
