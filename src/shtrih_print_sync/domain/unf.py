from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from .catalog import CatalogIssue
from .settings import MissingSku, MultipleSku
from .values import EMPTY_GUID, Row, bounded_integer, product_key


def sku_codes(
    skus: Sequence[Row],
    names: Mapping[str, str],
    missing: MissingSku,
) -> tuple[dict[str, tuple[int, int]], list[CatalogIssue]]:
    codes: dict[str, tuple[int, int]] = {}
    rows_by_product: dict[str, list[Row]] = {}
    for row in skus:
        key = str(UUID(product_key(row["Номенклатура_Key"])))
        if key not in names:
            raise ValueError("1С вернула SKU для товара вне текущего запроса.")
        rows_by_product.setdefault(key, []).append(row)
    issues: list[CatalogIssue] = []
    for key, name in names.items():
        rows = rows_by_product.get(key, [])
        base = [
            row
            for row in rows
            if row["Характеристика_Key"] == EMPTY_GUID
            and row["Партия_Key"] == EMPTY_GUID
        ]
        if not base:
            issues.append(
                CatalogIssue(
                    "sku_variant_only" if rows else "sku_missing",
                    "SKU",
                    "Не найден SKU без характеристики и партии."
                    if rows
                    else "Не найден SKU: в регистре нет записей по товару.",
                    name,
                    key,
                    value=", ".join(repr(row["SKU"]) for row in rows),
                    action="skip" if missing is MissingSku.SKIP else "block",
                    remedy="Назначьте товару SKU без характеристики и партии в 1С.",
                )
            )
            continue
        if len(base) != 1:
            issues.append(
                CatalogIssue(
                    "sku_ambiguous",
                    "SKU",
                    "Найдено несколько SKU без характеристики и партии.",
                    name,
                    key,
                    value=", ".join(repr(row["SKU"]) for row in base),
                    remedy="Оставьте одно однозначное назначение SKU в 1С.",
                )
            )
            continue
        value = base[0]["SKU"]
        try:
            sku = bounded_integer(value, "SKU для номера ПЛУ", 65535)
        except ValueError as error:
            issues.append(
                CatalogIssue(
                    "sku_invalid",
                    "SKU",
                    str(error),
                    name,
                    key,
                    value=repr(value),
                    remedy="Исправьте значение SKU в регистре 1С.",
                )
            )
        else:
            codes[key] = (sku, sku)
    return codes, issues


@dataclass(frozen=True)
class SkuIndex:
    by_sku: dict[int, list[Row]]
    base_skus: dict[str, set[int]]
    seen: set[str]
    issues: list[CatalogIssue]


def index_skus(
    skus: Sequence[Row], names: Mapping[str, str], multiple_sku: MultipleSku
) -> SkuIndex:
    by_sku: dict[int, list[Row]] = {}
    base_skus: dict[str, set[int]] = {}
    seen: set[str] = set()
    issues: list[CatalogIssue] = []
    for row in skus:
        key = str(UUID(product_key(row["Номенклатура_Key"])))
        if key not in names:
            raise ValueError("1С вернула SKU для товара вне текущего запроса.")
        seen.add(key)
        try:
            sku = bounded_integer(row["SKU"], "SKU", 999999)
        except ValueError as error:
            issues.append(
                CatalogIssue("sku_invalid", "SKU", str(error), names[key], key)
            )
        else:
            by_sku.setdefault(sku, []).append(row)
            if (
                row["Характеристика_Key"] == EMPTY_GUID
                and row["Партия_Key"] == EMPTY_GUID
            ):
                base_skus.setdefault(key, set()).add(sku)

    for sku, variants in by_sku.items():
        if len(variants) == 1:
            continue
        keys = {str(UUID(product_key(row["Номенклатура_Key"]))) for row in variants}
        if len(keys) == 1:
            # Варианты одного товара важны только при назначении этого SKU.
            continue
        for key in sorted(keys):
            issues.append(
                CatalogIssue(
                    "sku_ambiguous",
                    "SKU",
                    "В регистре найден неоднозначный SKU.",
                    names[key],
                    key,
                    str(sku),
                )
            )
    if multiple_sku == MultipleSku.STOP:
        for key, numbers in base_skus.items():
            if len(numbers) > 1:
                issues.append(
                    CatalogIssue(
                        "sku_ambiguous",
                        "SKU",
                        "Найдено несколько SKU без характеристики и партии.",
                        names[key],
                        key,
                        ", ".join(map(str, sorted(numbers))),
                    )
                )

    return SkuIndex(by_sku, base_skus, seen, issues)


def assigned_codes(
    index: SkuIndex,
    assignments: Sequence[Row],
    names: Mapping[str, str],
    *,
    fixed: bool,
) -> tuple[dict[str, tuple[int, int]], list[CatalogIssue]]:
    by_sku, base_skus, seen = index.by_sku, index.base_skus, index.seen
    issues = list(index.issues)
    blocked = {issue.product_key for issue in issues}

    codes: dict[str, tuple[int, int]] = {}
    for row in assignments:
        sku = bounded_integer(row["КодТовараSKU"], "SKU", 999999)
        variants = by_sku.get(sku)
        if not variants:
            raise ValueError("УНФ вернула ПЛУ для незапрошенного SKU.")
        variant = variants[0]
        key = str(UUID(product_key(variant["Номенклатура_Key"])))
        if key in blocked:
            continue
        if len(variants) > 1:
            issues.append(
                CatalogIssue(
                    "sku_ambiguous",
                    "SKU",
                    "Назначенный SKU относится к нескольким строкам товара.",
                    names[key],
                    key,
                    str(sku),
                )
            )
            continue
        if key in codes:
            issues.append(
                CatalogIssue(
                    "exchange_plu_ambiguous",
                    "ПЛУ",
                    "В правиле УНФ несколько назначений ПЛУ.",
                    names[key],
                    key,
                )
            )
            continue
        if any(
            variant[field] != EMPTY_GUID
            for field in ("Характеристика_Key", "Партия_Key")
        ):
            issues.append(
                CatalogIssue(
                    "sku_variant_only",
                    "SKU",
                    "В правиле назначен SKU с характеристикой или партией.",
                    names[key],
                    key,
                    str(sku),
                )
            )
            continue
        try:
            plu = bounded_integer(row["КодТовараPLU"], "ПЛУ", 65535)
        except ValueError as error:
            issues.append(
                CatalogIssue("plu_invalid", "ПЛУ", str(error), names[key], key)
            )
        else:
            codes[key] = (plu, sku)
    blocked = {issue.product_key for issue in issues}
    for key, name in names.items():
        if key in blocked:
            continue
        if key in codes:
            if len(base_skus[key]) > 1:
                plu, sku = codes[key]
                issues.append(
                    CatalogIssue(
                        "sku_selected_by_rule",
                        "SKU",
                        f"Из нескольких SKU выбран SKU {sku} по единственному назначению ПЛУ {plu}.",
                        name,
                        key,
                        action="warning",
                    )
                )
            continue
        has_sku = key in seen
        issues.append(
            CatalogIssue(
                "exchange_plu_missing" if has_sku else "sku_missing",
                "ПЛУ" if has_sku else "SKU",
                "Нет назначения ПЛУ в правиле УНФ."
                if has_sku
                else "Не найден SKU: в регистре нет записей по товару.",
                name,
                key,
                action="block" if fixed else "skip",
                remedy="Проверьте регистр SKU и правило обмена для весов в 1С.",
            )
        )
    return {key: pair for key, pair in codes.items() if key not in blocked}, issues


def wrong_price_units(
    latest: Mapping[str, Row], units: Sequence[Row], unit_type: str
) -> set[str]:
    kilos = {str(UUID(str(row["Ref_Key"]))) for row in units if row["Code"] == "166"}
    kilos.discard(EMPTY_GUID)
    if not kilos:
        raise ValueError("В классификаторе УНФ не найдена единица «килограмм» (166).")
    return {
        key
        for key, row in latest.items()
        if row["ЕдиницаИзмерения_Type"] != unit_type
        or str(row["ЕдиницаИзмерения"]).lower() not in kilos
    }
