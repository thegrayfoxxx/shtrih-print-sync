"""Подсказки мастера по опубликованным метаданным 1С."""

from aiohttp import ClientError
from python_1c_odata import Infobase, ODataError

from .domain.schema import BOOLEAN as BOOLEAN
from .domain.schema import CATALOG_NAMES as CATALOG_NAMES
from .domain.schema import LINK as LINK
from .domain.schema import NUMBER as NUMBER
from .domain.schema import NUMBER_OR_TEXT as NUMBER_OR_TEXT
from .domain.schema import PRICE_KIND_CATALOGS as PRICE_KIND_CATALOGS
from .domain.schema import PRICE_REGISTER_NAMES as PRICE_REGISTER_NAMES
from .domain.schema import ROLE_FIELDS as ROLE_FIELDS
from .domain.schema import TEXT as TEXT
from .domain.schema import Fields as Fields
from .domain.schema import NamedReference as NamedReference
from .domain.schema import PublishedSchema as PublishedSchema
from .domain.schema import named_references as named_references
from .domain.schema import unambiguous as unambiguous
from .domain.schema import weight_filter as weight_filter
from .odata import read_rows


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
    available = bool(kind_sets)
    for entity in kind_sets:
        try:
            rows = await read_rows(infobase, entity, ["Ref_Key", "Description"], None)
        except (ClientError, ODataError, OSError, ValueError):
            available = False
            continue
        references = named_references(rows)
        if len(references) != len(rows):
            available = False
        kinds.update((ref.key, ref) for ref in references)
    return PublishedSchema(
        catalogs,
        registers,
        tuple(
            sorted(kinds.values(), key=lambda kind: (kind.title.casefold(), kind.key))
        ),
        price_kinds_available=available,
    )
