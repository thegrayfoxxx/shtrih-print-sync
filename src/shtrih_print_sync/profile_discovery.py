"""Подсказки мастера по опубликованным метаданным 1С."""

from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from aiohttp import ClientError
from python_1c_odata import Infobase, ODataError

from .odata import Row, read_rows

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

CATALOG_NAMES = ("Catalog_Номенклатура", "Catalog_Товары", "Catalog_Goods")
PRICE_REGISTER_NAMES = (
    "InformationRegister_ЦеныНоменклатуры",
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


def unambiguous(names: tuple[str, ...], available: Collection[str]) -> str:
    matches = [name for name in names if name in available]
    return matches[0] if len(matches) == 1 else ""


async def discover_schema(infobase: Infobase) -> PublishedSchema:
    try:
        names = await infobase.entity_sets()
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None
    catalogs: dict[str, Fields] = {}
    registers: dict[str, Fields] = {}
    kind_sets: list[str] = []
    for name in names:
        if not name.startswith(("Catalog_", "InformationRegister_")):
            continue
        try:
            info = await infobase.entity_type_for_set(name)
        except KeyError:
            continue
        fields = {field.name: field.type for field in info.properties}
        if name in PRICE_KIND_CATALOGS:
            if (
                fields.get("Ref_Key") == "Edm.Guid"
                and fields.get("Description") == "Edm.String"
            ):
                kind_sets.append(name)
        elif name.startswith("Catalog_"):
            catalogs[name] = fields
        else:
            registers[name] = fields
    if not catalogs:
        raise ValueError(
            "В OData не опубликованы справочники. Проверьте состав публикации и права пользователя."
        )

    kinds: dict[str, NamedReference] = {}
    for entity in kind_sets:
        try:
            rows = await read_rows(infobase, entity, ["Ref_Key", "Description"], None)
        except (ClientError, ODataError, OSError, ValueError):
            continue
        kinds.update((ref.key, ref) for ref in named_references(rows))
    return PublishedSchema(
        catalogs,
        registers,
        tuple(
            sorted(kinds.values(), key=lambda kind: (kind.title.casefold(), kind.key))
        ),
    )


def named_references(rows: list[Row]) -> tuple[NamedReference, ...]:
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
