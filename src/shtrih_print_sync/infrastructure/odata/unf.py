from collections.abc import Sequence
from uuid import UUID

from ...domain.values import Row
from .client import Queries

UNF_RULES = "Catalog_ПравилаОбменаСПодключаемымОборудованиемOffline"
UNF_SKU = "InformationRegister_КодыТоваровSKU"
UNF_PLU = "InformationRegister_КодыТоваровPLUНаОборудовании"


SCALE_RULE_TYPE = "ВесыСПечатьюЭтикеток"


async def read_scale_rules(queries: Queries, rule: str) -> list[Row]:
    condition = f"DeletionMark eq false and Ref_Key eq guid'{UUID(rule)}'"
    rows = await queries.read(
        queries.infobase,
        UNF_RULES,
        ["Ref_Key", "Description", "ТипПодключаемогоОборудования"],
        condition,
    )
    return [
        row for row in rows if row["ТипПодключаемогоОборудования"] == SCALE_RULE_TYPE
    ]


async def read_unf_skus(queries: Queries, product_keys: Sequence[str]) -> list[Row]:
    try:
        return await queries.matching(
            UNF_SKU,
            ["SKU", "Номенклатура_Key", "Характеристика_Key", "Партия_Key"],
            None,
            [f"Номенклатура_Key eq guid'{UUID(key)}'" for key in product_keys],
        )
    except KeyError:
        raise ValueError(
            f"В OData не найден регистр SKU «{UNF_SKU}». "
            "Проверьте состав публикации и права доступа в 1С."
        ) from None


async def read_assignments(
    queries: Queries, rule: str, skus: Sequence[int]
) -> list[Row]:
    return await queries.matching(
        UNF_PLU,
        ["КодТовараSKU", "КодТовараPLU"],
        f"ПравилоОбмена_Key eq guid'{UUID(rule)}'",
        [f"КодТовараSKU eq {sku}" for sku in skus],
    )
