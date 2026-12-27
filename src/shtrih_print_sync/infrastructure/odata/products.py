from collections.abc import Mapping

from ...domain.groups import (
    ProductGroup,
    parse_groups,
    products_in_groups,
    resolve_groups,
)
from ...domain.settings import (
    UNF_CATALOG_ENTITY,
    UNF_DESCRIPTION_FIELD,
    UNF_SHELF_LIFE_FIELD,
    UNF_SHELF_LIFE_UNIT_FIELD,
    Profile,
)
from ...domain.values import Row
from .client import Queries, entity_metadata

UNF_CATALOG = UNF_CATALOG_ENTITY
UNF_DESCRIPTION = UNF_DESCRIPTION_FIELD
UNF_SHELF_LIFE = UNF_SHELF_LIFE_FIELD
UNF_SHELF_LIFE_UNIT = UNF_SHELF_LIFE_UNIT_FIELD


GROUP_FIELDS = {
    "Ref_Key": "Edm.Guid",
    "Parent_Key": "Edm.Guid",
    "IsFolder": "Edm.Boolean",
}


def has_product_hierarchy(fields: Mapping[str, str | None]) -> bool:
    return all(fields.get(key) == kind for key, kind in GROUP_FIELDS.items())


async def read_catalog_products(queries: Queries, profile: Profile) -> list[Row]:
    product_fields = [
        field
        for field in (
            profile.plu,
            profile.code,
            profile.name,
            profile.price,
            profile.product_key,
        )
        if field
    ]
    optional_fields: list[tuple[str, ...]] = []
    for fields, required in (
        ((profile.description_field,), profile.description_field_required),
        (
            (profile.shelf_life_field, profile.shelf_life_unit_field),
            profile.shelf_life_field_required,
        ),
    ):
        names = tuple(field for field in fields if field)
        if required:
            product_fields.extend(names)
        elif names:
            optional_fields.append(names)
    odata_filter = profile.filter
    allowed_groups: set[str] | None = None
    if profile.product_groups:
        groups = await read_product_groups(queries, profile.entity, profile.name)
        allowed_groups = resolve_groups(
            groups, profile.product_groups, profile.include_subgroups
        )
        product_fields.extend(
            field for field in ("Parent_Key", "IsFolder") if field not in product_fields
        )
        odata_filter = f"({odata_filter}) and (IsFolder eq false)"
    if profile.selected_products is None:
        if profile.excluded_products and "Ref_Key" not in product_fields:
            product_fields.append("Ref_Key")
        rows = await queries.read(
            queries.infobase,
            profile.entity,
            product_fields,
            odata_filter,
            optional_fields=optional_fields,
        )
    else:
        rows = await queries.matching(
            profile.entity,
            [*product_fields, "Ref_Key"],
            odata_filter,
            [f"Ref_Key eq guid'{key}'" for key in profile.selected_products],
            optional_fields=optional_fields,
        )
    if allowed_groups is not None:
        rows = products_in_groups(rows, allowed_groups)
    return rows


async def read_product_groups(
    queries: Queries, entity: str, name: str
) -> list[ProductGroup]:
    metadata = await entity_metadata(queries.infobase, entity)
    fields = {field.name: field.type for field in metadata.properties}
    if not has_product_hierarchy(fields):
        raise ValueError("Публикация 1С не содержит иерархию этого справочника.")
    condition = "IsFolder eq true"
    if fields.get("DeletionMark") == "Edm.Boolean":
        condition += " and DeletionMark eq false"
    rows = await queries.read(
        queries.infobase, entity, [*GROUP_FIELDS, name], condition
    )

    return parse_groups(rows, name)
