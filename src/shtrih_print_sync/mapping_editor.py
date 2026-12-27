"""Редактор именованного сопоставления полей 1С и проверка его образцом.

Компонент не читает настройки, не открывает подключение и ничего не
записывает. Администратор передаёт уже прочитанную схему ``PublishedSchema``,
идентификатор и название источника, а также текущее сопоставление, если оно
редактируется. Редактор возвращает канонический словарь технических полей:

``source``, ``title``, ``entity``, ``plu``, ``code``, ``name``, ``price``,
``product_key``, ``code_source``, ``exchange_rule`` и вложенный раздел
``prices`` с полями ``entity``, ``product_key``, ``value``, ``period``.

Бизнес-настройки ассортимента (отборы, выбранные товары, вид цены, правила
цен и сокращения названий) в сопоставление не входят. Форму и миграцию
сопоставлений по-прежнему определяет :mod:`shtrih_print_sync.config`, а
встраивание окна и выполнение асинхронной проверки — администратор.

Проверка «Проверить поля» необязательна. Администратор подключается к
сигналу :attr:`MappingEditorDialog.sample_requested`, сам читает схему и
вызывает :func:`sample_mapping`, затем показывает результат через
:meth:`MappingEditorDialog.show_sample_result` либо
:meth:`MappingEditorDialog.show_sample_error`.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from python_1c_odata import Infobase

from .config import (
    MAPPING_PRICE_FIELDS,
    MAPPING_TECHNICAL_FIELDS,
    UNF_DESCRIPTION_FIELD,
    UNF_SHELF_LIFE_FIELD,
    UNF_SHELF_LIFE_UNIT_FIELD,
    load_label_mapping,
)
from .config import (
    SHELF_LIFE_UNITS as SHELF_LIFE_UNIT_VALUES,
)
from .icons import icon_button
from .odata import (
    UNF_CATALOG,
    UNF_PRICES,
    UNF_SKU,
    UNIT_CATALOG,
    is_unf_price_register,
    unf_price_problem,
)
from .profile_discovery import (
    CATALOG_NAMES,
    LINK,
    NUMBER,
    NUMBER_OR_TEXT,
    PRICE_REGISTER_NAMES,
    ROLE_FIELDS,
    TEXT,
    Fields,
    PublishedSchema,
    unambiguous,
)

TITLE = "Сопоставление полей 1С"
HINT = (
    "Поля выбираются из уже прочитанных метаданных источника. "
    "Сохранение меняет только сопоставление в настройках, а не данные 1С."
)
SAMPLE_LIMIT = 3
PERIOD_TYPES = frozenset({"Edm.DateTime", "Edm.DateTimeOffset"})
LEGACY_RULE_HINT = (
    "Сохранённое правило обмена УНФ используется вместо полей ПЛУ и кода "
    "этикетки и сохранится при записи."
)
SKU_HINT = "ПЛУ и код этикетки берутся из регистра SKU УНФ."
PRICE_REGISTER_NOTE = (
    "Отдельная выборка строк регистра: без ассортимента нельзя проверить "
    "соответствие товару и выбранный вид цены."
)
UNF_DEFAULT_DESCRIPTION_FIELD = UNF_DESCRIPTION_FIELD
UNF_DEFAULT_SHELF_LIFE_FIELD = UNF_SHELF_LIFE_FIELD
UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD = UNF_SHELF_LIFE_UNIT_FIELD
SHELF_LIFE_UNITS = tuple(sorted(SHELF_LIFE_UNIT_VALUES))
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
_DESCRIPTION_SUGGESTIONS = (
    "Комментарий",
    "Описание",
    "ОписаниеТовара",
    "Description",
)
_SHELF_LIFE_SUGGESTIONS = (
    "СрокГодности",
    "СрокГодностиДней",
    "СрокДней",
    "ShelfLife",
    "ShelfLifeDays",
)
_SHELF_LIFE_UNIT_SUGGESTIONS = (
    "ЕдиницаИзмеренияСрокаГодности",
    "ЕдиницаСрока",
    "ЕдиницаИзмеренияСрокаГодности_Key",
    "ShelfLifeUnit",
)
_SHELF_LIFE_FIELD_TYPES = NUMBER_OR_TEXT
_SHELF_LIFE_UNIT_TYPES = TEXT

_ENTITY_TITLES = {
    UNF_CATALOG: "Номенклатура",
    UNF_PRICES: "Цены номенклатуры",
    UNF_SKU: "Коды товаров SKU",
    "Catalog_Товары": "Товары",
    "Catalog_Goods": "Товары",
    "InformationRegister_ЦеныТоваров": "Цены товаров",
    "InformationRegister_АктуальныеЦены": "Актуальные цены",
}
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


def _entity_title(name: str) -> str:
    return _ENTITY_TITLES.get(name, name)


def _form(parent: QWidget | None = None) -> QFormLayout:
    form = QFormLayout(parent)
    form.setContentsMargins(0, 0, 0, 0)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    return form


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
            f"Поле «{field}» для роли «{role}» отсутствует в наборе «{entity}». "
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
    fields: Fields = {}
    if not entity:
        problems.append("Выберите справочник товаров.")
    elif not schema.catalogs:
        problems.append(
            "В метаданных источника нет доступных справочников. Обновите метаданные."
        )
    elif entity not in schema.catalogs:
        problems.append(
            f"Справочник «{entity}» отсутствует в метаданных источника. "
            "Обновите метаданные и выберите доступный справочник."
        )
    else:
        fields = schema.catalogs[entity]

    exchange_rule = _text(mapping.get("exchange_rule"))
    code_source = _text(mapping.get("code_source"))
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
    if code_source:
        if entity == UNF_CATALOG:
            sku_fields = schema.registers.get(UNF_SKU, {})
            missing_sku = [
                field
                for field, allowed in (
                    ("SKU", NUMBER),
                    ("Номенклатура_Key", {"Edm.Guid"}),
                    ("Характеристика_Key", {"Edm.Guid"}),
                    ("Партия_Key", {"Edm.Guid"}),
                )
                if sku_fields.get(field) not in allowed
            ]
            if entity in schema.catalogs and fields.get("Ref_Key") != "Edm.Guid":
                missing_sku.insert(0, "Ref_Key")
            if missing_sku:
                problems.append(
                    "Для SKU УНФ в метаданных не хватает полей: "
                    f"{', '.join(missing_sku)}. Обновите метаданные или "
                    "выберите другие поля."
                )

    if fields:
        name = _text(mapping.get("name"))
        if name_problem := _role_problem(
            fields, entity, name, _GOODS_ROLES["name"][0], TEXT
        ):
            problems.append(name_problem)

        if not exchange_rule and not code_source:
            for key, role_key in (("plu", "plu"), ("code", "code")):
                value = plu if key == "plu" else code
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
                if problem := _role_problem(
                    price_fields, register, value, role, allowed
                ):
                    problems.append(problem)
            period = _text(prices.get("period"))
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
        prices_canon = {
            "entity": register,
            "product_key": _text(prices.get("product_key")),
            "value": _text(prices.get("value")),
        }
        period = _text(prices.get("period"))
        if period:
            prices_canon["period"] = period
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
    if prices is not None:
        technical["prices"] = prices_canon

    canonical: dict[str, object] = {"source": source, "title": title}
    for field in MAPPING_TECHNICAL_FIELDS:
        if field in technical:
            canonical[field] = technical[field]
    for field in (
        "description_field",
        "shelf_life_field",
        "shelf_life_unit_field",
        "shelf_life_unit",
    ):
        if field in technical and field not in canonical:
            canonical[field] = technical[field]
    if "prices" in technical:
        canonical["prices"] = {
            key: prices_canon[key]
            for key in MAPPING_PRICE_FIELDS
            if key in prices_canon
        }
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


def _format_value(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, (str, int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, default=str)


@dataclass(frozen=True)
class MappingSampleSection:
    """Первые строки одного набора или регистра для примера полей."""

    role: str
    label: str
    entity: str
    fields: tuple[str, ...]
    rows: tuple[dict[str, object], ...]
    note: str = ""


@dataclass(frozen=True)
class MappingSample:
    """Результат :func:`sample_mapping` по разделам без склейки регистров."""

    sections: tuple[MappingSampleSection, ...]

    @property
    def main(self) -> MappingSampleSection | None:
        return self.sections[0] if self.sections else None

    @property
    def prices(self) -> MappingSampleSection | None:
        return next(
            (section for section in self.sections if section.role == "prices"),
            None,
        )


def format_mapping_sample(sample: MappingSample) -> str:
    """Показать образцы отдельными подписанными блоками."""
    blocks: list[str] = []
    for section in sample.sections:
        lines = [f"{section.label} (поля: {', '.join(section.fields)}):"]
        if section.rows:
            for index, row in enumerate(section.rows, start=1):
                values = "; ".join(
                    f"{field}={_format_value(row.get(field))}"
                    for field in section.fields
                )
                lines.append(f"  {index}. {values}")
        else:
            lines.append("  Строк для примера нет.")
        if section.note:
            lines.append(f"  {section.note}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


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


def _sample_problems(
    fields: Fields,
    entity: str,
    checks: Sequence[tuple[str, str, str, frozenset[str]]],
) -> list[str]:
    problems: list[str] = []
    for key, field, role, allowed in checks:
        if not field:
            problems.append(f"В сопоставлении не указано поле «{key}».")
        elif field not in fields:
            problems.append(
                f"{entity}: в OData отсутствует поле «{field}» для роли «{role}»."
            )
        elif fields[field] not in allowed:
            problems.append(
                f"{entity}: поле «{field}» для роли «{role}» имеет "
                f"неподходящий тип {fields[field]}."
            )
    return problems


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
    name = _sample_text(mapping, "name")
    exchange_rule = _sample_text(mapping, "exchange_rule")
    code_source = _sample_text(mapping, "code_source")
    plu = _sample_text(mapping, "plu")
    code = _sample_text(mapping, "code")
    product_key = _sample_text(mapping, "product_key")
    price = _sample_text(mapping, "price")
    prices_raw = mapping.get("prices")
    prices: Mapping[str, object] | None = None
    if prices_raw is not None:
        if not isinstance(prices_raw, Mapping):
            raise ValueError("Раздел «prices» в сопоставлении должен быть объектом.")
        prices = prices_raw

    problems: list[str] = []
    optional = _parse_optional_settings(mapping, problems)
    if not entity:
        problems.append("В сопоставлении не указан справочник товаров (entity).")
    if not name:
        problems.append("В сопоставлении не указано название товара (name).")
    _mode_problems(
        problems,
        exchange_rule=exchange_rule,
        code_source=code_source,
        plu=plu,
        code=code,
    )
    if not exchange_rule and not code_source:
        if not plu:
            problems.append("В сопоставлении не выбран номер ПЛУ (plu).")
        if not code:
            problems.append("В сопоставлении не выбран код этикетки (code).")
    if (exchange_rule or code_source or prices is not None) and not product_key:
        problems.append("Для выбранного режима нужен ключ товара (product_key).")
    if prices is not None:
        if price:
            problems.append("Выберите поле цены в товаре или отдельный набор цен.")
        for key in ("entity", "product_key", "value"):
            if not _sample_text(prices, key):
                problems.append(f"В prices не указано поле «{key}».")
    elif not price:
        problems.append("В сопоставлении не выбрана цена (price или prices).")
    if problems:
        raise ValueError(" ".join(dict.fromkeys(problems)))

    catalog_checks: list[tuple[str, str, str, frozenset[str]]] = [
        ("name", name, _GOODS_ROLES["name"][0], TEXT)
    ]
    if exchange_rule or code_source:
        role, allowed = _GOODS_ROLES["product_key"]
        catalog_checks.append(("product_key", product_key, role, allowed))
    else:
        for key, value in (("plu", plu), ("code", code)):
            role, allowed = _GOODS_ROLES[key]
            catalog_checks.append((key, value, role, allowed))
    if prices is not None:
        if not (exchange_rule or code_source):
            role, allowed = _GOODS_ROLES["product_key"]
            catalog_checks.append(("product_key", product_key, role, allowed))
    else:
        role, allowed = _GOODS_ROLES["price"]
        catalog_checks.append(("price", price, role, allowed))

    catalog_fields, catalog_keys = await _entity_metadata(infobase, entity)
    problems = _sample_problems(catalog_fields, entity, catalog_checks)
    problems.extend(_optional_catalog_problems(catalog_fields, entity, optional))

    register = ""
    register_fields: Fields = {}
    register_keys: tuple[str, ...] = ()
    price_checks: list[tuple[str, str, str, frozenset[str]]] = []
    if prices is not None:
        register = _sample_text(prices, "entity")
        for key, role, allowed in _PRICE_REGISTER_ROLES:
            price_checks.append((key, _sample_text(prices, key), role, allowed))
        period = _sample_text(prices, "period")
        if period:
            price_checks.append(("period", period, "период цены", PERIOD_TYPES))
        try:
            register_fields, register_keys = await _entity_metadata(infobase, register)
            units = None
            if is_unf_price_register(register):
                units, _ = await _entity_metadata(infobase, UNIT_CATALOG)
        except ValueError as error:
            problems.append(str(error))
        else:
            problems.extend(_sample_problems(register_fields, register, price_checks))
            if problem := unf_price_problem(register, register_fields, units):
                problems.append(problem)
    if problems:
        raise ValueError(" ".join(dict.fromkeys(problems)))

    mapped_catalog_fields: list[str] = []
    for field in MAPPING_TECHNICAL_FIELDS:
        if (
            field
            in {"entity", "code_source", "exchange_rule"} | OPTIONAL_MAPPING_FIELDS
        ):
            continue
        value = _sample_text(mapping, field)
        if value and value not in mapped_catalog_fields:
            mapped_catalog_fields.append(value)
    for field in _optional_catalog_fields(catalog_fields, entity, optional):
        if field not in mapped_catalog_fields:
            mapped_catalog_fields.append(field)
    catalog_rows = await _sample_rows(
        infobase,
        entity,
        catalog_keys,
        tuple(mapped_catalog_fields),
        limit,
    )
    main_label = (
        f"Справочник товаров — {_entity_title(entity)}"
        if entity.startswith("Catalog_")
        else f"Набор — {_entity_title(entity)}"
    )
    main_note = ""
    if entity.startswith("InformationRegister_"):
        main_label = f"Регистр — {_entity_title(entity)}"
        main_note = PRICE_REGISTER_NOTE
    sections = [
        MappingSampleSection(
            "entity",
            main_label,
            entity,
            tuple(mapped_catalog_fields),
            catalog_rows,
            main_note,
        )
    ]

    if prices is not None:
        mapped_price_fields: list[str] = []
        for key in MAPPING_PRICE_FIELDS:
            if key == "entity":
                continue
            value = _sample_text(prices, key)
            if value and value not in mapped_price_fields:
                mapped_price_fields.append(value)
        price_fields = tuple(mapped_price_fields)
        price_rows = await _sample_rows(
            infobase,
            register,
            register_keys,
            price_fields,
            limit,
        )
        sections.append(
            MappingSampleSection(
                "prices",
                f"Регистр цен — {_entity_title(register)}",
                register,
                price_fields,
                price_rows,
                PRICE_REGISTER_NOTE,
            )
        )
    return MappingSample(tuple(sections))


class MappingEditorDialog(QDialog):
    """Редактор одного сопоставления полей для уже выбранного источника 1С."""

    sample_requested = Signal()

    def __init__(
        self,
        schema: PublishedSchema,
        source_id: str,
        source_title: str = "",
        mapping: Mapping[str, object] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.schema = schema
        self.source_id = _text(source_id)
        self.source_title = _text(source_title)
        self._existing: dict[str, object] = (
            dict(mapping) if isinstance(mapping, Mapping) else {}
        )
        self._input_source = _text(self._existing.get("source"))
        self._source_conflict = bool(
            self._input_source and self._input_source != self.source_id
        )
        self._legacy_rule = _text(self._existing.get("exchange_rule"))
        self._existing_sku = _text(self._existing.get("code_source")) == "unf_sku"
        prices = self._existing.get("prices")
        self._has_prices = "prices" in self._existing
        self._existing_prices: Mapping[str, object] = (
            prices if isinstance(prices, Mapping) else {}
        )
        self._loading = True
        self._checking_sample = False
        self._sample_stale = False
        self._accepted_mapping: dict[str, object] | None = None
        self.setWindowTitle(TITLE)
        self.setMinimumSize(460, 320)
        self.resize(600, 680)
        self._build()
        self._load()
        self._loading = False
        self._sync_visibility()
        self._validate_live(force=bool(self._existing))
        self.title_edit.setFocus()

    @property
    def accepted_mapping(self) -> dict[str, object] | None:
        return (
            dict(self._accepted_mapping) if self._accepted_mapping is not None else None
        )

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.source_label = QLabel()
        self.source_label.setObjectName("subtitle")
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)
        hint = QLabel(HINT)
        hint.setObjectName("subtitle")
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.scroll_area = scroll
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)

        general = _form()
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Например, «Основные поля»")
        self.title_edit.setAccessibleName("Название сопоставления")
        general.addRow("Название сопоставления", self.title_edit)
        body.addLayout(general)

        goods_group = QGroupBox("Товары")
        goods_layout = QVBoxLayout(goods_group)
        goods_layout.setContentsMargins(10, 10, 10, 10)
        goods_layout.setSpacing(6)
        self._catalog_form = _form()
        self.catalog = QComboBox()
        self.catalog.setAccessibleName("Справочник товаров")
        self._catalog_form.addRow("Справочник товаров", self.catalog)
        self.goods: dict[str, QComboBox] = {}
        for role, caption in (
            ("name", "Название товара"),
            ("plu", "Номер на весах (ПЛУ)"),
            ("code", "Код товара для этикетки"),
        ):
            combo = QComboBox()
            combo.setAccessibleName(caption)
            self.goods[role] = combo
            self._catalog_form.addRow(caption, combo)
        self.plu = self.goods["plu"]
        self.code = self.goods["code"]
        self.use_sku = QCheckBox("Брать ПЛУ и код этикетки из SKU УНФ")
        self.use_sku.setAccessibleName("Брать ПЛУ и код из SKU УНФ")
        self._catalog_form.addRow(self.use_sku)
        self.sku_hint = QLabel(SKU_HINT)
        self.sku_hint.setObjectName("subtitle")
        self.sku_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.sku_hint.setWordWrap(True)
        self._catalog_form.addRow(self.sku_hint)

        self.exchange_rule_label = QLabel("Правило обмена УНФ")
        self.exchange_rule = QLineEdit()
        self.exchange_rule.setReadOnly(True)
        self.exchange_rule.setAccessibleName("Сохранённое правило обмена УНФ")
        self._catalog_form.addRow(self.exchange_rule_label, self.exchange_rule)
        self.legacy_hint = QLabel(LEGACY_RULE_HINT)
        self.legacy_hint.setObjectName("subtitle")
        self.legacy_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.legacy_hint.setWordWrap(True)
        self._catalog_form.addRow(self.legacy_hint)

        self.product_key = QComboBox()
        self.product_key.setAccessibleName("Ключ товара в справочнике")
        self._catalog_form.addRow("Ключ товара в справочнике", self.product_key)
        goods_layout.addLayout(self._catalog_form)
        body.addWidget(goods_group)

        optional_group = QGroupBox("Описание и срок годности")
        optional_layout = QVBoxLayout(optional_group)
        optional_layout.setContentsMargins(10, 10, 10, 10)
        optional_layout.setSpacing(6)
        self._description_form = _form()
        self.description_mode = QComboBox()
        self.description_mode.addItem("Автоматически (правила УНФ)", "auto")
        self.description_mode.addItem("Не читать (явно отключено)", "disabled")
        self.description_mode.addItem("Поле источника", "custom")
        self.description_mode.setAccessibleName("Режим чтения описания товара")
        self._description_form.addRow("Описание товара", self.description_mode)
        self.description_field = QComboBox()
        self.description_field.setAccessibleName("Поле описания товара")
        self._description_form.addRow("Поле описания", self.description_field)
        self.description_hint = QLabel()
        self.description_hint.setObjectName("subtitle")
        self.description_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.description_hint.setWordWrap(True)
        self._description_form.addRow(self.description_hint)
        optional_layout.addLayout(self._description_form)

        self._shelf_life_form = _form()
        self.shelf_life_mode = QComboBox()
        self.shelf_life_mode.addItem("Автоматически (правила УНФ)", "auto")
        self.shelf_life_mode.addItem("Не читать (явно отключено)", "disabled")
        self.shelf_life_mode.addItem("Поле источника", "custom")
        self.shelf_life_mode.setAccessibleName("Режим чтения срока годности")
        self._shelf_life_form.addRow("Срок годности", self.shelf_life_mode)
        self.shelf_life_field = QComboBox()
        self.shelf_life_field.setAccessibleName("Поле срока годности")
        self._shelf_life_form.addRow("Поле срока годности", self.shelf_life_field)
        self.shelf_life_unit_mode = QComboBox()
        self.shelf_life_unit_mode.addItem("Не выбрано", "")
        self.shelf_life_unit_mode.addItem("Поле единицы в источнике", "field")
        self.shelf_life_unit_mode.addItem("Фиксированная единица", "fixed")
        self.shelf_life_unit_mode.setAccessibleName(
            "Способ определения единицы срока годности"
        )
        self._shelf_life_form.addRow(
            "Единица срока годности", self.shelf_life_unit_mode
        )
        self.shelf_life_unit_field = QComboBox()
        self.shelf_life_unit_field.setAccessibleName("Поле единицы срока годности")
        self._shelf_life_form.addRow("Поле единицы", self.shelf_life_unit_field)
        self.shelf_life_unit = QComboBox()
        self._set_shelf_life_unit_options(self.shelf_life_unit, "")
        self.shelf_life_unit.setAccessibleName("Фиксированная единица срока годности")
        self._shelf_life_form.addRow("Фиксированная единица", self.shelf_life_unit)
        self.shelf_life_hint = QLabel()
        self.shelf_life_hint.setObjectName("subtitle")
        self.shelf_life_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.shelf_life_hint.setWordWrap(True)
        self._shelf_life_form.addRow(self.shelf_life_hint)
        optional_layout.addLayout(self._shelf_life_form)
        body.addWidget(optional_group)

        price_group = QGroupBox("Цена за кг")
        price_layout = QVBoxLayout(price_group)
        price_layout.setContentsMargins(10, 10, 10, 10)
        price_layout.setSpacing(6)
        price_form = _form()
        self.price_mode = QComboBox()
        self.price_mode.addItem("Цена в карточке товара", "inline")
        self.price_mode.addItem("Отдельный набор цен", "separate")
        self.price_mode.setAccessibleName("Источник цены")
        price_form.addRow("Источник цены", self.price_mode)
        price_layout.addLayout(price_form)

        self.inline = QWidget()
        inline_form = _form(self.inline)
        self.inline_price = QComboBox()
        self.inline_price.setAccessibleName("Поле с ценой")
        inline_form.addRow("Поле с ценой", self.inline_price)
        price_layout.addWidget(self.inline)

        self.separate = QWidget()
        separate_form = _form(self.separate)
        self.register = QComboBox()
        self.register.setAccessibleName("Набор цен")
        separate_form.addRow("Набор цен", self.register)
        self.price_product_key = QComboBox()
        self.price_product_key.setAccessibleName("Ссылка на товар в ценах")
        separate_form.addRow("Ссылка на товар в ценах", self.price_product_key)
        self.price_value = QComboBox()
        self.price_value.setAccessibleName("Поле с ценой")
        separate_form.addRow("Поле с ценой", self.price_value)
        self.period = QComboBox()
        self.period.setAccessibleName("Период цены")
        separate_form.addRow("Период цены", self.period)
        price_layout.addWidget(self.separate)
        body.addWidget(price_group)

        self.error = QLabel()
        self.error.setObjectName("inlineError")
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.setAccessibleName("Ошибка полей сопоставления")
        self.error.hide()
        body.addWidget(self.error)

        self.sample_success = QLabel()
        self.sample_success.setObjectName("status")
        self.sample_success.setTextFormat(Qt.TextFormat.PlainText)
        self.sample_success.setWordWrap(True)
        self.sample_success.setAccessibleName("Результат проверки полей")
        self.sample_success.hide()
        body.addWidget(self.sample_success)

        self.sample_error = QLabel()
        self.sample_error.setObjectName("inlineError")
        self.sample_error.setTextFormat(Qt.TextFormat.PlainText)
        self.sample_error.setWordWrap(True)
        self.sample_error.setAccessibleName("Ошибка проверки полей")
        self.sample_error.hide()
        body.addWidget(self.sample_error)
        body.addStretch(1)

        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.check_button = icon_button("Проверить поля", "view", "secondaryButton")
        self.check_button.setToolTip(
            "Прочитать до 3 первых строк из 1С только для проверки полей. "
            "Данные в 1С не записываются."
        )
        self.check_button.setAccessibleName("Проверить поля по образцу")
        self.check_button.clicked.connect(self._check_fields)
        actions.addWidget(self.check_button)
        actions.addStretch(1)
        self.save_button = icon_button("Сохранить", "save", "primaryButton")
        self.save_button.clicked.connect(self.accept)
        actions.addWidget(self.save_button)
        self.cancel_button = icon_button("Отмена", "back", "secondaryButton")
        self.cancel_button.clicked.connect(self.reject)
        actions.addWidget(self.cancel_button)
        layout.addLayout(actions)

        self.catalog.currentIndexChanged.connect(self._catalog_changed)
        self.register.currentIndexChanged.connect(self._register_changed)
        self.price_mode.currentIndexChanged.connect(self._mode_changed)
        self.use_sku.toggled.connect(self._sku_changed)
        self.title_edit.textChanged.connect(self._changed)
        self.description_mode.currentIndexChanged.connect(
            self._description_mode_changed
        )
        self.description_field.currentIndexChanged.connect(self._changed)
        self.shelf_life_mode.currentIndexChanged.connect(self._shelf_life_mode_changed)
        self.shelf_life_field.currentIndexChanged.connect(self._changed)
        self.shelf_life_unit_mode.currentIndexChanged.connect(
            self._shelf_life_unit_mode_changed
        )
        self.shelf_life_unit_field.currentIndexChanged.connect(self._changed)
        self.shelf_life_unit.currentIndexChanged.connect(self._changed)
        for combo in (
            *self.goods.values(),
            self.product_key,
            self.inline_price,
            self.price_product_key,
            self.price_value,
            self.period,
        ):
            combo.currentIndexChanged.connect(self._changed)

    def _load(self) -> None:
        label = self.source_title or self.source_id
        self.source_label.setText(
            f"Источник 1С: {label}" if label else "Источник 1С не выбран."
        )
        existing_title = self._existing.get("title")
        title = existing_title.strip() if isinstance(existing_title, str) else ""
        self.title_edit.setText(title or self.source_title)
        self.exchange_rule.setText(self._legacy_rule)
        self.price_mode.setCurrentIndex(1 if self._has_prices else 0)
        self._load_optional_modes()
        entity = _text(self._existing.get("entity"))
        _set_entity_options(self.catalog, self.schema.catalogs, entity)
        _populate_current = {
            role: _text(self._existing.get(role))
            for role in ("name", "plu", "code", "price", "product_key")
        }
        for key in ("description_field", "shelf_life_field", "shelf_life_unit_field"):
            raw = self._existing.get(key)
            if isinstance(raw, str):
                _populate_current[key] = raw
        sku_checked = self._existing_sku if self._existing else None
        self._populate_catalog_fields(_populate_current, sku_checked=sku_checked)
        register = _text(self._existing_prices.get("entity"))
        _set_entity_options(
            self.register, self.schema.registers, register, register=True
        )
        register_current = (
            {
                "product_key": _text(self._existing_prices.get("product_key")),
                "value": _text(self._existing_prices.get("value")),
                "price_product_key": _text(self._existing_prices.get("product_key")),
                "price_value": _text(self._existing_prices.get("value")),
                "period": _text(self._existing_prices.get("period")),
            }
            if self._existing_prices
            else None
        )
        self._populate_register_fields(register_current)

    def _set_shelf_life_unit_options(self, combo: QComboBox, current: str = "") -> None:
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem("Дни (days)", "days")
            combo.addItem("Месяцы (months)", "months")
            preferred = _text(current)
            if preferred and preferred not in SHELF_LIFE_UNITS:
                combo.addItem(f"{preferred} — недопустимо", preferred)
                combo.setCurrentIndex(combo.count() - 1)
            elif preferred:
                combo.setCurrentIndex(combo.findData(preferred))
            else:
                combo.setCurrentIndex(0)

    def _load_optional_modes(self) -> None:
        self._shelf_unit_conflict: tuple[str, str] | None = None
        existing = self._existing

        def mode_value(key: str) -> str:
            if key not in existing:
                return "auto"
            value = existing[key]
            if value is False:
                return "disabled"
            if isinstance(value, str):
                return "custom"
            return "auto"

        description_mode = mode_value("description_field")
        shelf_life_mode = mode_value("shelf_life_field")
        with QSignalBlocker(self.description_mode):
            self.description_mode.setCurrentIndex(
                max(self.description_mode.findData(description_mode), 0)
            )
        with QSignalBlocker(self.shelf_life_mode):
            self.shelf_life_mode.setCurrentIndex(
                max(self.shelf_life_mode.findData(shelf_life_mode), 0)
            )

        unit_index = self.shelf_life_unit_mode.findData("")
        if shelf_life_mode == "custom":
            has_unit_field = "shelf_life_unit_field" in existing
            has_fixed_unit = "shelf_life_unit" in existing
            if has_unit_field and has_fixed_unit:
                raw_field = existing.get("shelf_life_unit_field")
                raw_fixed = existing.get("shelf_life_unit")
                self._shelf_unit_conflict = (
                    _text(raw_field),
                    _text(raw_fixed),
                )
                self.shelf_life_unit_mode.addItem(
                    "Заданы оба варианта — выберите один", "conflict"
                )
                unit_index = self.shelf_life_unit_mode.findData("conflict")
            elif has_unit_field:
                unit_index = self.shelf_life_unit_mode.findData("field")
            elif has_fixed_unit:
                unit_index = self.shelf_life_unit_mode.findData("fixed")
                raw_fixed = existing.get("shelf_life_unit")
                self._set_shelf_life_unit_options(
                    self.shelf_life_unit,
                    raw_fixed if isinstance(raw_fixed, str) else "",
                )
        with QSignalBlocker(self.shelf_life_unit_mode):
            self.shelf_life_unit_mode.setCurrentIndex(max(unit_index, 0))

    def _populate_optional_fields(self, values: Mapping[str, str]) -> None:
        fields = self.schema.catalogs.get(_selected(self.catalog), {})
        _set_field_options(
            self.description_field,
            fields,
            "name",
            TEXT,
            values.get("description_field", ""),
            preferred_names=_DESCRIPTION_SUGGESTIONS,
        )
        _set_field_options(
            self.shelf_life_field,
            fields,
            "name",
            _SHELF_LIFE_FIELD_TYPES,
            values.get("shelf_life_field", ""),
            preferred_names=_SHELF_LIFE_SUGGESTIONS,
        )
        _set_field_options(
            self.shelf_life_unit_field,
            fields,
            "name",
            _SHELF_LIFE_UNIT_TYPES,
            values.get("shelf_life_unit_field", ""),
            preferred_names=_SHELF_LIFE_UNIT_SUGGESTIONS,
        )

    def _populate_catalog_fields(
        self,
        current: Mapping[str, str] | None = None,
        *,
        sku_checked: bool | None = None,
    ) -> None:
        fields = self.schema.catalogs.get(_selected(self.catalog), {})
        values = current or {}
        _set_field_options(
            self.goods["name"], fields, "name", TEXT, values.get("name", "")
        )
        _set_field_options(
            self.goods["plu"],
            fields,
            "plu",
            NUMBER_OR_TEXT,
            values.get("plu", ""),
        )
        _set_field_options(
            self.goods["code"],
            fields,
            "code",
            NUMBER_OR_TEXT,
            values.get("code", ""),
        )
        _set_field_options(
            self.inline_price,
            fields,
            "price",
            NUMBER_OR_TEXT,
            values.get("price", ""),
        )
        _set_field_options(
            self.product_key,
            fields,
            "product_key",
            LINK,
            values.get("product_key", ""),
        )
        self._populate_optional_fields(values)
        can_use_sku = self._can_use_sku()
        if self._legacy_rule:
            target_sku = False
            visible_sku = False
        elif sku_checked is not None:
            target_sku = sku_checked
            visible_sku = can_use_sku or sku_checked
        else:
            target_sku = can_use_sku
            visible_sku = can_use_sku
        with QSignalBlocker(self.use_sku):
            self.use_sku.setChecked(bool(target_sku))
            self.use_sku.setVisible(visible_sku)

    def _populate_register_fields(
        self, current: Mapping[str, str] | None = None
    ) -> None:
        fields = self.schema.registers.get(_selected(self.register), {})
        values = current or {}
        _set_field_options(
            self.price_product_key,
            fields,
            "price_product_key",
            LINK,
            values.get("price_product_key", ""),
        )
        _set_field_options(
            self.price_value,
            fields,
            "price_value",
            NUMBER_OR_TEXT,
            values.get("price_value", ""),
        )
        _set_period_options(self.period, fields, values.get("period", ""))

    def _can_use_sku(self) -> bool:
        entity = _selected(self.catalog)
        fields = self.schema.catalogs.get(entity, {})
        sku_fields = self.schema.registers.get(UNF_SKU, {})
        return (
            entity == UNF_CATALOG
            and fields.get("Ref_Key") == "Edm.Guid"
            and sku_fields.get("SKU") in NUMBER
            and all(
                sku_fields.get(field) == "Edm.Guid"
                for field in (
                    "Номенклатура_Key",
                    "Характеристика_Key",
                    "Партия_Key",
                )
            )
        )

    def _catalog_changed(self) -> None:
        if self._loading:
            return
        self._populate_catalog_fields(None)
        self._changed()

    def _register_changed(self) -> None:
        if self._loading:
            return
        self._populate_register_fields(None)
        self._changed()

    def _mode_changed(self) -> None:
        if self._loading:
            return
        self._changed()

    def _sku_changed(self) -> None:
        if self._loading:
            return
        self._changed()

    def _description_mode_changed(self) -> None:
        if self._loading:
            return
        self._changed()

    def _shelf_life_mode_changed(self) -> None:
        if self._loading:
            return
        if _selected(self.shelf_life_mode) == "custom" and not _selected(
            self.shelf_life_unit_mode
        ):
            fields = self._catalog_fields()
            if fields.get(UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD) in _SHELF_LIFE_UNIT_TYPES:
                with QSignalBlocker(self.shelf_life_unit_mode):
                    self.shelf_life_unit_mode.setCurrentIndex(
                        self.shelf_life_unit_mode.findData("field")
                    )
                if not _selected(self.shelf_life_unit_field):
                    index = self.shelf_life_unit_field.findData(
                        UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD
                    )
                    if index >= 0:
                        with QSignalBlocker(self.shelf_life_unit_field):
                            self.shelf_life_unit_field.setCurrentIndex(index)
            else:
                with QSignalBlocker(self.shelf_life_unit_mode):
                    self.shelf_life_unit_mode.setCurrentIndex(
                        self.shelf_life_unit_mode.findData("fixed")
                    )
                if _selected(self.shelf_life_unit) not in SHELF_LIFE_UNITS:
                    with QSignalBlocker(self.shelf_life_unit):
                        self.shelf_life_unit.setCurrentIndex(0)
        self._changed()

    def _shelf_life_unit_mode_changed(self) -> None:
        if self._loading:
            return
        unit_mode = _selected(self.shelf_life_unit_mode)
        if unit_mode != "conflict":
            self._shelf_unit_conflict = None
        if (
            unit_mode == "fixed"
            and _selected(self.shelf_life_unit) not in SHELF_LIFE_UNITS
        ):
            with QSignalBlocker(self.shelf_life_unit):
                self.shelf_life_unit.setCurrentIndex(0)
        self._changed()

    def _catalog_fields(self) -> Fields:
        return self.schema.catalogs.get(_selected(self.catalog), {})

    def _description_hint_text(self) -> str:
        fields = self._catalog_fields()
        mode = _selected(self.description_mode)
        if mode == "disabled":
            return "Описание товара не читается: чтение явно отключено."
        if mode == "auto":
            if _selected(self.catalog) != UNF_CATALOG:
                return (
                    "Автоматически описание не читается: для выбранного "
                    "справочника нет поля УНФ по умолчанию."
                )
            field = UNF_DEFAULT_DESCRIPTION_FIELD
            if field not in fields:
                return (
                    f"Поле УНФ «{field}» отсутствует в метаданных источника — "
                    "описание автоматически не читается."
                )
            if fields[field] not in TEXT:
                return (
                    f"Поле УНФ «{field}» имеет неподходящий тип {fields[field]} — "
                    "описание не будет прочитано."
                )
            return f"Автоматически читается поле УНФ «{field}»."
        if mode == "custom":
            field = _selected(self.description_field)
            if not field:
                return "Выберите поле описания товара в источнике."
            if field not in fields:
                return f"Поле «{field}» отсутствует в метаданных источника."
            if fields[field] not in TEXT:
                return (
                    f"Поле «{field}» имеет неподходящий тип {fields[field]} "
                    "для описания товара."
                )
            return f"Описание товара читается из поля «{field}»."
        return ""

    def _shelf_life_hint_text(self) -> str:
        fields = self._catalog_fields()
        mode = _selected(self.shelf_life_mode)
        if mode == "disabled":
            return "Срок годности не читается: чтение явно отключено."
        if mode == "auto":
            if _selected(self.catalog) != UNF_CATALOG:
                return (
                    "Автоматически срок годности не читается: для выбранного "
                    "справочника нет полей УНФ по умолчанию."
                )
            field = UNF_DEFAULT_SHELF_LIFE_FIELD
            unit = UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD
            if field not in fields and unit not in fields:
                return (
                    f"Поля УНФ «{field}» и «{unit}» отсутствуют в метаданных "
                    "источника — срок годности автоматически не читается."
                )
            if field not in fields:
                return (
                    f"Поле УНФ «{field}» отсутствует в метаданных источника — "
                    "срок годности автоматически не читается."
                )
            if unit not in fields:
                return (
                    f"Поле УНФ «{unit}» отсутствует в метаданных источника — "
                    "срок годности автоматически не читается."
                )
            if fields[field] not in _SHELF_LIFE_FIELD_TYPES:
                return (
                    f"Поле УНФ «{field}» имеет неподходящий тип {fields[field]} — "
                    "срок годности не будет прочитан."
                )
            if fields[unit] not in _SHELF_LIFE_UNIT_TYPES:
                return (
                    f"Поле УНФ «{unit}» имеет неподходящий тип {fields[unit]} — "
                    "срок годности не будет прочитан."
                )
            return f"Автоматически читаются поля УНФ «{field}» и «{unit}»."
        if mode == "custom":
            field = _selected(self.shelf_life_field)
            if not field:
                return "Выберите поле срока годности в источнике."
            if field not in fields:
                return f"Поле «{field}» отсутствует в метаданных источника."
            if fields[field] not in _SHELF_LIFE_FIELD_TYPES:
                return (
                    f"Поле «{field}» имеет неподходящий тип {fields[field]} "
                    "для срока годности."
                )
            unit_mode = _selected(self.shelf_life_unit_mode)
            if unit_mode == "field":
                unit_field = _selected(self.shelf_life_unit_field)
                if not unit_field:
                    return "Выберите поле единицы срока годности в источнике."
                if unit_field not in fields:
                    return (
                        f"Поле единицы «{unit_field}» отсутствует в метаданных "
                        "источника."
                    )
                if fields[unit_field] not in _SHELF_LIFE_UNIT_TYPES:
                    return (
                        f"Поле единицы «{unit_field}» имеет неподходящий тип "
                        f"{fields[unit_field]}."
                    )
                return (
                    f"Срок годности читается из поля «{field}», единица — "
                    f"из поля «{unit_field}»."
                )
            if unit_mode == "fixed":
                unit = _selected(self.shelf_life_unit)
                if unit not in SHELF_LIFE_UNITS:
                    return "Выберите фиксированную единицу: дни или месяцы."
                label = "дни" if unit == "days" else "месяцы"
                return (
                    f"Срок годности читается из поля «{field}», единица "
                    f"фиксированная: {label}."
                )
            if unit_mode == "conflict":
                return (
                    "В сохранённом сопоставлении заданы оба варианта единицы — "
                    "выберите один."
                )
            return (
                "Выберите единицу срока годности: поле источника или "
                "фиксированную единицу."
            )
        return ""

    def _changed(self, *_args: object) -> None:
        if self._loading:
            return
        self._sync_visibility()
        self._validate_live(force=True)
        self.clear_sample()

    def _sync_visibility(self) -> None:
        legacy = bool(self._legacy_rule)
        separate = self.price_mode.currentIndex() == 1
        can_use_sku = self._can_use_sku()
        sku = self.use_sku.isChecked() and not legacy
        self.inline.setVisible(not separate)
        self.separate.setVisible(separate)
        self.use_sku.setVisible((can_use_sku or self._existing_sku) and not legacy)
        self.use_sku.setEnabled(not legacy)
        if legacy:
            with QSignalBlocker(self.use_sku):
                self.use_sku.setChecked(False)
        self.plu.setEnabled(not sku and not legacy)
        self.code.setEnabled(not sku and not legacy)
        self.exchange_rule_label.setVisible(legacy)
        self.exchange_rule.setVisible(legacy)
        self.legacy_hint.setVisible(legacy)
        if legacy:
            hint = LEGACY_RULE_HINT
            show_hint = True
        elif sku:
            hint = SKU_HINT
            show_hint = True
        else:
            hint = ""
            show_hint = False
        self.sku_hint.setText(hint)
        self.sku_hint.setVisible(show_hint)
        self._catalog_form.setRowVisible(self.product_key, legacy or sku or separate)

        description_mode = _selected(self.description_mode)
        self._description_form.setRowVisible(
            self.description_field, description_mode == "custom"
        )
        description_hint = self._description_hint_text()
        self.description_hint.setText(description_hint)
        self.description_hint.setVisible(bool(description_hint))

        shelf_life_mode = _selected(self.shelf_life_mode)
        show_shelf_life = shelf_life_mode == "custom"
        unit_mode = _selected(self.shelf_life_unit_mode)
        self._shelf_life_form.setRowVisible(self.shelf_life_field, show_shelf_life)
        self._shelf_life_form.setRowVisible(self.shelf_life_unit_mode, show_shelf_life)
        self._shelf_life_form.setRowVisible(
            self.shelf_life_unit_field,
            show_shelf_life and unit_mode == "field",
        )
        self._shelf_life_form.setRowVisible(
            self.shelf_life_unit,
            show_shelf_life and unit_mode == "fixed",
        )
        shelf_life_hint = self._shelf_life_hint_text()
        self.shelf_life_hint.setText(shelf_life_hint)
        self.shelf_life_hint.setVisible(bool(shelf_life_hint))

    def _raw_mapping(self) -> dict[str, object]:
        mapping: dict[str, object] = {
            "source": self.source_id,
            "title": self.title_edit.text().strip(),
        }
        entity = _selected(self.catalog)
        if entity:
            mapping["entity"] = entity
        name = _selected(self.goods["name"])
        if name:
            mapping["name"] = name
        if self._legacy_rule:
            mapping["exchange_rule"] = self._legacy_rule
            mapping["product_key"] = _selected(self.product_key)
        elif self.use_sku.isChecked():
            mapping["code_source"] = "unf_sku"
            mapping["product_key"] = _selected(self.product_key)
        else:
            if value := _selected(self.goods["plu"]):
                mapping["plu"] = value
            if value := _selected(self.goods["code"]):
                mapping["code"] = value
        if self.price_mode.currentIndex() == 1:
            if not (self._legacy_rule or self.use_sku.isChecked()):
                mapping["product_key"] = _selected(self.product_key)
            prices: dict[str, object] = {}
            register = _selected(self.register)
            if register:
                prices["entity"] = register
            key = _selected(self.price_product_key)
            if key:
                prices["product_key"] = key
            value = _selected(self.price_value)
            if value:
                prices["value"] = value
            period = _selected(self.period)
            if period:
                prices["period"] = period
            mapping["prices"] = prices
        else:
            if value := _selected(self.inline_price):
                mapping["price"] = value
        description_mode = _selected(self.description_mode)
        if description_mode == "disabled":
            mapping["description_field"] = False
        elif description_mode == "custom":
            mapping["description_field"] = _selected(self.description_field)
        shelf_life_mode = _selected(self.shelf_life_mode)
        if shelf_life_mode == "disabled":
            mapping["shelf_life_field"] = False
        elif shelf_life_mode == "custom":
            mapping["shelf_life_field"] = _selected(self.shelf_life_field)
            unit_mode = _selected(self.shelf_life_unit_mode)
            if unit_mode == "field":
                mapping["shelf_life_unit_field"] = _selected(self.shelf_life_unit_field)
            elif unit_mode == "fixed":
                mapping["shelf_life_unit"] = _selected(self.shelf_life_unit)
            elif unit_mode == "conflict" and self._shelf_unit_conflict is not None:
                field_unit, fixed_unit = self._shelf_unit_conflict
                mapping["shelf_life_unit_field"] = field_unit
                mapping["shelf_life_unit"] = fixed_unit
        return mapping

    def proposal(self) -> dict[str, object]:
        """Вернуть каноническое сопоставление или объяснить, что не выбрано."""
        if self._source_conflict:
            raise ValueError(
                "Сопоставление относится к другому источнику 1С. Откройте его "
                "из нужного источника или создайте новое сопоставление."
            )
        return validate_mapping(self._raw_mapping(), self.schema)

    def _set_validation_error(self, text: str) -> None:
        self.error.setText(text)
        self.error.setVisible(bool(text))

    def _validate_live(self, *, force: bool = False) -> None:
        if not force:
            self._set_validation_error("")
            return
        try:
            self.proposal()
        except ValueError as error:
            self._set_validation_error(str(error))
        else:
            self._set_validation_error("")

    def _sample_pending(self) -> None:
        self._checking_sample = True
        self._sample_stale = False
        self.sample_error.hide()
        self.sample_success.setText("Проверка полей…")
        self.sample_success.show()
        self.check_button.setText("Проверка полей…")
        self.check_button.setEnabled(False)
        self.save_button.setEnabled(False)

    def _finish_sample(self) -> None:
        self._checking_sample = False
        self.check_button.setText("Проверить поля")
        self.check_button.setEnabled(True)
        self.save_button.setEnabled(True)

    def discard_stale_sample(self, proposal: Mapping[str, object]) -> bool:
        """Завершить проверку, если поля редактировались после её запуска."""
        try:
            if not self._sample_stale and self.proposal() == proposal:
                return False
        except ValueError:
            pass  # После правки обязательное поле может оказаться пустым.
        self._finish_sample()
        self.sample_success.setText("Поля изменены. Проверьте их ещё раз.")
        return True

    def clear_sample(self) -> None:
        """Убрать устаревший результат проверки после изменения полей."""
        if self._checking_sample:
            self._sample_stale = True
            self.sample_success.setText(
                "Поля изменены. Дождитесь окончания проверки и проверьте их ещё раз."
            )
            return
        self.sample_success.hide()
        self.sample_error.hide()
        self.sample_success.clear()
        self.sample_error.clear()

    def show_sample_result(self, result: MappingSample | str) -> None:
        """Показать успешный результат проверки полей."""
        self._finish_sample()
        if isinstance(result, MappingSample):
            details = format_mapping_sample(result)
            text = f"Поля проверены.\n{details}" if details else "Поля проверены."
        else:
            text = str(result).strip() or "Поля проверены."
        self.sample_error.hide()
        self.sample_success.setText(text)
        self.sample_success.show()
        self.scroll_area.ensureWidgetVisible(self.sample_success)

    def show_sample_error(self, error: str | BaseException) -> None:
        """Показать ошибку проверки полей в том же окне."""
        self._finish_sample()
        message = str(error).strip() or "Не удалось прочитать пример полей."
        if not message.casefold().startswith(("ошибка", "не удалось", "проверка")):
            message = f"Ошибка проверки полей: {message}"
        self.sample_success.hide()
        self.sample_error.setText(message)
        self.sample_error.show()
        self.scroll_area.ensureWidgetVisible(self.sample_error)

    def _check_fields(self) -> None:
        if self._checking_sample:
            return
        try:
            self.proposal()
        except ValueError as error:
            self._set_validation_error(str(error))
            self.show_sample_error(error)
            return
        self._set_validation_error("")
        self._sample_pending()
        self.sample_requested.emit()

    def accept(self) -> None:
        if self._checking_sample:
            return
        try:
            mapping = self.proposal()
        except ValueError as error:
            self._set_validation_error(str(error))
            return
        self._set_validation_error("")
        self._finish_sample()
        self._accepted_mapping = mapping
        super().accept()

    def reject(self) -> None:
        self._finish_sample()
        super().reject()


__all__ = [
    "MappingEditorDialog",
    "MappingSample",
    "MappingSampleSection",
    "SAMPLE_LIMIT",
    "format_mapping_sample",
    "sample_mapping",
    "validate_mapping",
]
