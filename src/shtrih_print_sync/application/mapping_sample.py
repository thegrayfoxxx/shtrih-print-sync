from collections.abc import Mapping
from dataclasses import dataclass

from ..domain.schema import (
    UNF_CATALOG,
    UNF_PRICES,
    UNF_SKU,
    PublishedSchema,
)
from ..domain.settings import MAPPING_PRICE_FIELDS, MAPPING_TECHNICAL_FIELDS
from .mapping import (
    OPTIONAL_MAPPING_FIELDS,
    _optional_catalog_fields,
    _parse_optional_settings,
    validate_mapping,
)

SAMPLE_LIMIT = 3
PRICE_REGISTER_NOTE = (
    "Отдельная выборка строк регистра: без ассортимента нельзя проверить "
    "соответствие товару и выбранный вид цены."
)
_ENTITY_TITLES = {
    UNF_CATALOG: "Номенклатура",
    UNF_PRICES: "Цены номенклатуры",
    UNF_SKU: "Коды товаров SKU",
    "Catalog_Товары": "Товары",
    "Catalog_Goods": "Товары",
    "InformationRegister_ЦеныТоваров": "Цены товаров",
    "InformationRegister_АктуальныеЦены": "Актуальные цены",
}


def _entity_title(name: str) -> str:
    return _ENTITY_TITLES.get(name, name)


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


def sample_sections(
    mapping: Mapping[str, object], schema: PublishedSchema
) -> tuple[MappingSampleSection, ...]:
    """Проверить все наборы до первого запроса строк и определить поля выборки."""
    mapping = validate_mapping(mapping, schema)
    entity = str(mapping["entity"])
    optional = _parse_optional_settings(mapping, [])
    excluded = {"entity", "code_source", "exchange_rule"} | OPTIONAL_MAPPING_FIELDS
    fields = [
        str(mapping[key])
        for key in MAPPING_TECHNICAL_FIELDS
        if key in mapping and key not in excluded
    ]
    fields.extend(_optional_catalog_fields(schema.catalogs[entity], entity, optional))
    label = "Справочник товаров" if entity.startswith("Catalog_") else "Набор"
    note = ""
    if entity.startswith("InformationRegister_"):
        label = "Регистр"
        note = PRICE_REGISTER_NOTE
    main = MappingSampleSection(
        "entity",
        f"{label} — {_entity_title(entity)}",
        entity,
        tuple(dict.fromkeys(fields)),
        (),
        note,
    )
    prices = mapping.get("prices")
    if not isinstance(prices, Mapping):
        return (main,)
    register = str(prices["entity"])
    price_fields = tuple(
        dict.fromkeys(
            str(prices[key])
            for key in MAPPING_PRICE_FIELDS
            if key != "entity" and key in prices
        )
    )
    return main, MappingSampleSection(
        "prices",
        f"Регистр цен — {_entity_title(register)}",
        register,
        price_fields,
        (),
        PRICE_REGISTER_NOTE,
    )
