"""Подсказки мастера по опубликованным метаданным 1С."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from .settings import UNF_CATALOG_ENTITY

type Fields = dict[str, str | None]

BOOLEAN = frozenset({"Edm.Boolean"})
TEXT = frozenset({"Edm.String"})
LINK = frozenset({"Edm.Guid", "Edm.String"})
NUMBER = frozenset(
    {
        "Edm.Byte",
        "Edm.SByte",
        "Edm.Int16",
        "Edm.Int32",
        "Edm.Int64",
        "Edm.Decimal",
        "Edm.Double",
        "Edm.Single",
    }
)
NUMBER_OR_TEXT = NUMBER | TEXT

UNF_CATALOG = UNF_CATALOG_ENTITY
UNF_PRICES = "InformationRegister_ЦеныНоменклатуры"
UNF_SKU = "InformationRegister_КодыТоваровSKU"
UNIT_CATALOG = "Catalog_КлассификаторЕдиницИзмерения"
CATALOG_NAMES = (UNF_CATALOG, "Catalog_Товары", "Catalog_Goods")
PRICE_REGISTER_NAMES = (
    UNF_PRICES,
    "InformationRegister_ЦеныТоваров",
    "InformationRegister_АктуальныеЦены",
)
PRICE_KIND_CATALOGS = (
    "Catalog_ВидыЦен",
    "Catalog_ВидыЦенНоменклатуры",
    "Catalog_ТипыЦенНоменклатуры",
)

ROLE_FIELDS = {
    "weight": ("Весовой", "ВесовойТовар", "ЭтоВесовойТовар", "IsWeighted", "Weighted"),
    "plu": ("ПЛУ", "PLU", "НомерПЛУ", "PLUNumber"),
    "code": ("КодДляЭтикетки", "КодВесовогоТовара", "LabelCode"),
    "name": ("Description", "Наименование"),
    "price": ("ЦенаЗаКг", "ЦенаЗаКилограмм", "PricePerKg"),
    "product_key": ("Ref_Key",),
    "price_product_key": ("Номенклатура_Key", "Товар_Key", "Product_Key"),
    "price_value": ("Цена", "Price", "ЦенаЗаКг", "PricePerKg"),
    "price_kind": (
        "ВидЦены_Key",
        "ВидЦен_Key",
        "ТипЦен_Key",
        "ВидЦеныНоменклатуры_Key",
        "PriceType_Key",
    ),
}


@dataclass(frozen=True)
class NamedReference:
    key: str
    title: str


@dataclass(frozen=True)
class PublishedSchema:
    catalogs: dict[str, Fields]
    registers: dict[str, Fields]
    price_kinds: tuple[NamedReference, ...] = ()
    price_kinds_available: bool = False


def unambiguous(names: tuple[str, ...], available: Collection[str]) -> str:
    matches = [name for name in names if name in available]
    return matches[0] if len(matches) == 1 else ""


def named_references(
    rows: Sequence[Mapping[str, object]],
) -> tuple[NamedReference, ...]:
    references = []
    for row in rows:
        title, key = row["Description"], row["Ref_Key"]
        if not isinstance(title, str) or not title.strip() or not isinstance(key, str):
            continue
        try:
            references.append(NamedReference(str(UUID(key)), title.strip()))
        except ValueError:
            continue
    return tuple(sorted(references, key=lambda ref: (ref.title.casefold(), ref.key)))


def weight_filter(fields: Fields, marker: str, custom: str) -> str:
    if custom:
        return custom
    if fields.get(marker) not in BOOLEAN:
        raise ValueError(
            "Выберите признак весового товара или задайте отбор в расширенных настройках."
        )
    parts = [f"{marker} eq true"]
    parts.extend(
        f"{field} eq false"
        for field in ("IsFolder", "DeletionMark", "Недействителен")
        if fields.get(field) in BOOLEAN
    )
    return " and ".join(parts)


def price_kind_fields(fields: Fields) -> list[str]:
    return [
        name for name in ROLE_FIELDS["price_kind"] if fields.get(name) == "Edm.Guid"
    ]


def missing_sku_fields(schema: PublishedSchema, entity: str, key: str) -> list[str]:
    fields = schema.registers.get(UNF_SKU, {})
    missing = []
    if schema.catalogs.get(entity, {}).get(key) != "Edm.Guid":
        missing.append(key or "Ref_Key")
    if fields.get("SKU") not in NUMBER:
        missing.append("SKU")
    missing.extend(
        name
        for name in ("Номенклатура_Key", "Характеристика_Key", "Партия_Key")
        if fields.get(name) != "Edm.Guid"
    )
    return missing


def can_use_sku(schema: PublishedSchema, entity: str) -> bool:
    return entity == UNF_CATALOG and not missing_sku_fields(schema, entity, "Ref_Key")


def has_product_hierarchy(fields: Fields) -> bool:
    return (
        fields.get("Ref_Key") == fields.get("Parent_Key") == "Edm.Guid"
        and fields.get("IsFolder") in BOOLEAN
    )
