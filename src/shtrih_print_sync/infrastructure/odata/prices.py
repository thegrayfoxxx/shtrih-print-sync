from collections.abc import Mapping
from uuid import UUID

from ...domain.settings import Prices
from ...domain.values import Row
from .client import Queries

UNF_PRICES = "InformationRegister_ЦеныНоменклатуры"
UNF_PRICE_FIELDS = ("Характеристика_Key", "ЕдиницаИзмерения", "ЕдиницаИзмерения_Type")


UNIT_CATALOG = "Catalog_КлассификаторЕдиницИзмерения"


def is_unf_price_register(entity: str) -> bool:
    return entity == UNF_PRICES


def unf_price_problem(
    entity: str,
    fields: Mapping[str, str | None],
    units: Mapping[str, str | None] | None,
) -> str:
    if not is_unf_price_register(entity):
        return ""
    missing = [field for field in UNF_PRICE_FIELDS if field not in fields]
    if not missing:
        if units is None:
            return f"Для проверки цены за килограмм опубликуйте {UNIT_CATALOG}."
        entity = UNIT_CATALOG
        missing = [field for field in ("Ref_Key", "Code") if field not in units]
        if not missing:
            return ""
    return (
        f"{entity}: для проверки цены за килограмм в OData "
        f"отсутствуют поля: {', '.join(missing)}."
    )


async def read_price_rows(
    queries: Queries, source: Prices, names: Mapping[str, object]
) -> list[Row]:
    fields = [source.product_key, source.value]
    unf = is_unf_price_register(source.entity)
    if source.period:
        fields.append(source.period)
    if unf:
        fields.extend(UNF_PRICE_FIELDS)
        rows = await queries.matching(
            source.entity,
            fields,
            source.filter,
            [f"{source.product_key} eq guid'{UUID(key)}'" for key in sorted(names)],
        )
    else:
        rows = await queries.read(
            queries.infobase, source.entity, fields, source.filter
        )

    return rows


async def read_units(queries: Queries) -> list[Row]:
    try:
        return await queries.read(
            queries.infobase, UNIT_CATALOG, ["Ref_Key", "Code"], "Code eq '166'"
        )
    except KeyError:
        raise ValueError(f"В OData отсутствует набор «{UNIT_CATALOG}».") from None
