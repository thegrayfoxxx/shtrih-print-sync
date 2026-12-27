"""Чтение опубликованного ассортимента и цен из 1С."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from itertools import batched
from uuid import UUID

from python_1c_odata import Infobase

from .catalog import (
    LABEL_NAME_LENGTH,
    MAX_SHELF_LIFE_DAYS,
    CatalogIssue,
    CatalogResult,
    CatalogValidationError,
    IssueCode,
    Product,
    bounded_integer,
    label_lines,
    price_to_kopecks,
    validate_catalog,
)
from .config import (
    UNF_CATALOG_ENTITY,
    UNF_DESCRIPTION_FIELD,
    UNF_SHELF_LIFE_FIELD,
    UNF_SHELF_LIFE_UNIT_FIELD,
    MissingPrice,
    MissingSku,
    MultipleSku,
    Prices,
    Profile,
    iana_timezone,
)
from .diagnostics import Trace, step

type Row = Mapping[str, object]

PAGE_SIZE = 200
UNF_CATALOG = UNF_CATALOG_ENTITY
UNF_DESCRIPTION = UNF_DESCRIPTION_FIELD
UNF_SHELF_LIFE = UNF_SHELF_LIFE_FIELD
UNF_SHELF_LIFE_UNIT = UNF_SHELF_LIFE_UNIT_FIELD
UNF_PRICES = "InformationRegister_ЦеныНоменклатуры"
UNF_PRICE_FIELDS = ("Характеристика_Key", "ЕдиницаИзмерения", "ЕдиницаИзмерения_Type")
UNF_RULES = "Catalog_ПравилаОбменаСПодключаемымОборудованиемOffline"
UNF_SKU = "InformationRegister_КодыТоваровSKU"
UNF_PLU = "InformationRegister_КодыТоваровPLUНаОборудовании"
UNIT_CATALOG = "Catalog_КлассификаторЕдиницИзмерения"
SCALE_RULE_TYPE = "ВесыСПечатьюЭтикеток"
EMPTY_GUID = str(UUID(int=0))
GROUP_FIELDS = {
    "Ref_Key": "Edm.Guid",
    "Parent_Key": "Edm.Guid",
    "IsFolder": "Edm.Boolean",
}


@dataclass(frozen=True)
class ProductGroup:
    key: str
    title: str
    parent: str


def has_product_hierarchy(fields: Mapping[str, str | None]) -> bool:
    return all(fields.get(key) == kind for key, kind in GROUP_FIELDS.items())


async def _odata_response[T](request: Awaitable[T]) -> T:
    """Не передавать в интерфейс фрагменты ответа из ошибок разбора."""
    try:
        return await request
    except ValueError:
        raise ValueError(
            "Не удалось разобрать ответ 1С. Проверьте публикацию OData."
        ) from None


async def entity_metadata(infobase: Infobase, entity: str):
    try:
        return await _odata_response(infobase.entity_type_for_set(entity))
    except KeyError:
        raise ValueError("Нужный набор отсутствует в метаданных OData.") from None
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None


async def read_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
    *,
    optional_fields: Sequence[tuple[str, ...]] = (),
) -> list[Row]:
    metadata = await entity_metadata(infobase, entity)
    available = {field.name for field in metadata.properties}
    unknown = set(fields) - available
    if unknown:
        raise ValueError(
            f"{entity}: в OData отсутствуют поля {', '.join(sorted(unknown))}."
        )
    if not metadata.keys:
        raise ValueError(f"{entity}: у ресурса нет ключей для постраничного чтения.")

    extra_fields: list[str] = []
    for group in optional_fields:
        if available.issuperset(group):
            extra_fields.extend(group)
    selected = tuple(dict.fromkeys((*metadata.keys, *fields, *extra_fields)))
    order = ",".join(metadata.keys)

    async def count() -> int:
        result = await _odata_response(
            infobase.get(f"{entity}/$count", odata_filter=odata_filter)
        )
        if type(result) is not int or result < 0:
            raise ValueError(f"{entity}: 1С не вернула количество записей.")
        return result

    total = await count()

    async def read_page(offset: int) -> list[Row]:
        page = await _odata_response(
            infobase.get(
                entity,
                select=selected,
                odata_filter=odata_filter,
                orderby=order,
                skip=offset,
                top=PAGE_SIZE,
            )
        )
        if not isinstance(page, dict) or not isinstance(
            value := page.get("value"), list
        ):
            raise ValueError(f"{entity}: некорректный ответ 1С.")
        if not value or offset + len(value) > total:
            raise ValueError(
                f"{entity}: количество записей изменилось во время чтения."
            )
        for row in value:
            if not isinstance(row, dict) or any(field not in row for field in selected):
                raise ValueError(f"{entity}: 1С не вернула все запрошенные поля.")
        return value

    rows: list[Row] = []
    seen: set[tuple[object, ...]] = set()
    pages = 0
    while len(rows) < total:
        for row in await read_page(len(rows)):
            keys = tuple(row[key] for key in metadata.keys)
            if (
                any(type(key) not in (str, int, float, bool) for key in keys)
                or keys in seen
            ):
                raise ValueError(
                    f"{entity}: некорректный или повторяющийся ключ записи."
                )
            seen.add(keys)
            rows.append(row)
        pages += 1

    if pages <= 1:
        return rows

    # $skip может пропустить товар при замене строк без изменения $count.
    # Сравниваем по позиции в порядке ключей, независимо от размеров страниц.
    seen.clear()
    if await count() != total:
        raise ValueError(f"{entity}: количество записей изменилось во время чтения.")
    offset = 0
    while offset < total:
        for current in await read_page(offset):
            previous = rows[offset]
            if any(
                type(current[field]) is not type(previous[field])
                or current[field] != previous[field]
                for field in selected
            ):
                raise ValueError(
                    f"{entity}: данные 1С изменились во время чтения. "
                    "Повторите подготовку после завершения изменений в 1С."
                )
            offset += 1
    return rows


def product_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Пустой ключ товара для связи с регистрами.")
    return value


async def read_matching_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
    matches: Sequence[str],
    *,
    optional_fields: Sequence[tuple[str, ...]] = (),
) -> list[Row]:
    rows: list[Row] = []
    for batch in batched(matches, 15):
        condition = " or ".join(batch)
        if odata_filter:
            condition = f"({odata_filter}) and ({condition})"
        rows.extend(
            await read_rows(
                infobase, entity, fields, condition, optional_fields=optional_fields
            )
        )
    return rows


async def read_scale_rules(infobase: Infobase, rule: str) -> list[Row]:
    condition = f"DeletionMark eq false and Ref_Key eq guid'{UUID(rule)}'"
    rows = await read_rows(
        infobase,
        UNF_RULES,
        ["Ref_Key", "Description", "ТипПодключаемогоОборудования"],
        condition,
    )
    return [
        row for row in rows if row["ТипПодключаемогоОборудования"] == SCALE_RULE_TYPE
    ]


async def read_unf_skus(infobase: Infobase, product_keys: Sequence[str]) -> list[Row]:
    try:
        return await read_matching_rows(
            infobase,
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


async def read_unf_codes(
    infobase: Infobase,
    names: Mapping[str, str],
    rule: str,
    *,
    fixed: bool,
    multiple_sku: MultipleSku = MultipleSku.ASSIGNED,
) -> tuple[dict[str, tuple[int, int]], list[CatalogIssue]]:
    if not await read_scale_rules(infobase, rule):
        raise ValueError("Выбранное правило обмена для весов не найдено или удалено.")
    skus = await read_unf_skus(infobase, list(names))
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
    blocked = {issue.product_key for issue in issues}
    assignments = await read_matching_rows(
        infobase,
        UNF_PLU,
        ["КодТовараSKU", "КодТовараPLU"],
        f"ПравилоОбмена_Key eq guid'{UUID(rule)}'",
        [f"КодТовараSKU eq {sku}" for sku in by_sku],
    )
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


def local_price_period(value: datetime, timezone: str, raw: str) -> datetime:
    """Переводит локальную дату 1С в UTC, не угадывая часовой пояс машины."""
    zone = iana_timezone(timezone)
    first = value.replace(tzinfo=zone, fold=0)
    second = value.replace(tzinfo=zone, fold=1)
    if first.utcoffset() == second.utcoffset():
        return first.astimezone(UTC)
    if any(
        candidate.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != value
        for candidate in (first, second)
    ):
        raise ValueError(
            f"1С вернула несуществующую дату записи цены «{raw}» "
            f"в часовом поясе «{timezone}» из-за перехода на летнее время. "
            "Публикуйте даты с часовым поясом."
        )
    raise ValueError(
        f"1С вернула неоднозначную дату записи цены «{raw}» "
        f"в часовом поясе «{timezone}» из-за перехода на летнее время. "
        "Публикуйте даты с часовым поясом."
    )


def price_period(value: object, *, timezone: str | None = None) -> datetime:
    if not isinstance(value, str):
        raise ValueError("1С не вернула дату записи цены.")
    try:
        period = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("1С вернула некорректную дату записи цены.") from None
    try:
        if period.tzinfo is not None:
            return period.astimezone(UTC)
        if timezone is None:
            raise ValueError(
                f"1С вернула дату записи цены «{value}» без часового пояса. "
                "Укажите «Часовой пояс 1С» в подключении ([source].timezone, "
                "например Europe/Moscow) или публикуйте даты со смещением."
            )
        return local_price_period(period, timezone, value)
    except OverflowError:
        raise ValueError(
            "Дата записи цены выходит за поддерживаемый диапазон."
        ) from None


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


async def read_prices(
    infobase: Infobase,
    source: Prices,
    names: Mapping[str, object],
    *,
    timezone: str | None = None,
    cutoff: datetime | None = None,
    issues: list[CatalogIssue] | None = None,
    future_only: set[str] | None = None,
    effective_periods: dict[str, datetime] | None = None,
) -> tuple[dict[str, object], set[str]]:
    fields = [source.product_key, source.value]
    unf = is_unf_price_register(source.entity)
    if source.period:
        fields.append(source.period)
    if unf:
        fields.extend(UNF_PRICE_FIELDS)
        rows = await read_matching_rows(
            infobase,
            source.entity,
            fields,
            source.filter,
            [f"{source.product_key} eq guid'{UUID(key)}'" for key in sorted(names)],
        )
    else:
        rows = await read_rows(infobase, source.entity, fields, source.filter)

    latest: dict[str, Row] = {}
    periods: dict[str, datetime] = {}
    ties: set[str] = set()
    if source.period and cutoff is None:
        cutoff = datetime.now(UTC)
    for row in rows:
        key = row[source.product_key]
        if not isinstance(key, str):
            continue
        if unf:
            if row["Характеристика_Key"] != EMPTY_GUID:
                continue
            key = str(UUID(key))
        if key not in names:
            continue
        if not source.period:
            if key in latest:
                ties.add(key)
                continue
        else:
            try:
                period = price_period(row[source.period], timezone=timezone)
            except ValueError as error:
                if issues is None:
                    raise
                issues.append(
                    CatalogIssue(
                        "price_period_invalid",
                        "Цена за кг",
                        str(error),
                        str(names[key] or ""),
                        key,
                    )
                )
                continue
            if cutoff is not None and period > cutoff:
                if future_only is not None:
                    future_only.add(key)
                continue
            if key in periods and period < periods[key]:
                continue
            if periods.get(key) == period:
                ties.add(key)
                continue
            ties.discard(key)
            periods[key] = period
        latest[key] = row
    if ties:
        reason = (
            "На последнюю дату у товара несколько цен."
            if source.period
            else "Для одного товара найдено несколько цен."
        )
        if issues is None:
            raise ValueError(f"{reason} Проверьте отбор цен.")
        issues.extend(
            CatalogIssue(
                "price_ambiguous",
                "Цена за кг",
                reason,
                str(names[key] or ""),
                key,
                remedy="Проверьте вид цены и отбор цен в ассортименте.",
            )
            for key in sorted(ties)
        )
    wrong_units: set[str] = set()
    if unf and latest:
        try:
            units = await read_rows(
                infobase, UNIT_CATALOG, ["Ref_Key", "Code"], "Code eq '166'"
            )
        except KeyError:
            raise ValueError(f"В OData отсутствует набор «{UNIT_CATALOG}».") from None
        kilos = {
            str(UUID(str(row["Ref_Key"]))) for row in units if row["Code"] == "166"
        }
        kilos.discard(EMPTY_GUID)
        if not kilos:
            raise ValueError(
                "В классификаторе УНФ не найдена единица «килограмм» (166)."
            )
        wrong_units = {
            key
            for key, row in latest.items()
            if row["ЕдиницаИзмерения_Type"] != f"StandardODATA.{UNIT_CATALOG}"
            or str(row["ЕдиницаИзмерения"]).lower() not in kilos
        }
        if wrong_units and not source.skip_wrong_unit and issues is None:
            examples = ", ".join(sorted(str(names[key]) for key in wrong_units)[:5])
            raise ValueError(
                f"Цена указана не за килограмм у товаров "
                f"({len(wrong_units)}): {examples}."
            )
    if future_only is not None:
        future_only.difference_update(latest)
    if effective_periods is not None:
        effective_periods.update(periods)
    return {key: row[source.value] for key, row in latest.items()}, wrong_units


async def read_catalog_products(
    infobase: Infobase, profile: Profile, issues: list[CatalogIssue]
) -> list[Row]:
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
        groups = await read_product_groups(infobase, profile.entity, profile.name)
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
        rows = await read_rows(
            infobase,
            profile.entity,
            product_fields,
            odata_filter,
            optional_fields=optional_fields,
        )
    else:
        rows = await read_matching_rows(
            infobase,
            profile.entity,
            [*product_fields, "Ref_Key"],
            odata_filter,
            [f"Ref_Key eq guid'{key}'" for key in profile.selected_products],
            optional_fields=optional_fields,
        )
    if allowed_groups is not None:
        rows = products_in_groups(rows, allowed_groups)
    if profile.selected_products is not None:
        _check_selected_products(rows, profile.selected_products, issues)
    return rows


def _check_selected_products(
    rows: list[Row], selected: tuple[str, ...], issues: list[CatalogIssue]
) -> None:
    selection = set(selected)
    found = {str(UUID(product_key(row["Ref_Key"]))) for row in rows}
    if found - selection:
        raise ValueError("1С вернула товары вне сохранённого выбора.")
    issues.extend(
        CatalogIssue(
            "selected_product_missing",
            "Отбор товаров",
            "Не найдены выбранные товары: позиция отсутствует в текущем отборе.",
            "",
            key,
            remedy="Откройте ассортимент и обновите список.",
        )
        for key in sorted(selection - found)
    )


async def read_product_groups(
    infobase: Infobase, entity: str, name: str
) -> list[ProductGroup]:
    metadata = await entity_metadata(infobase, entity)
    fields = {field.name: field.type for field in metadata.properties}
    if not has_product_hierarchy(fields):
        raise ValueError("Публикация 1С не содержит иерархию этого справочника.")
    condition = "IsFolder eq true"
    if fields.get("DeletionMark") == "Edm.Boolean":
        condition += " and DeletionMark eq false"
    rows = await read_rows(infobase, entity, [*GROUP_FIELDS, name], condition)
    groups: dict[str, ProductGroup] = {}
    for row in rows:
        key = str(UUID(product_key(row["Ref_Key"])))
        parent = _parent_key(row)
        title = row[name]
        if (
            row["IsFolder"] is not True
            or key == EMPTY_GUID
            or key in groups
            or not isinstance(title, str)
            or not title.strip()
        ):
            raise ValueError("1С вернула некорректную группу товаров.")
        groups[key] = ProductGroup(key, title.strip(), parent)
    return list(groups.values())


def resolve_groups(
    groups: Sequence[ProductGroup], selected: tuple[str, ...], include_subgroups: bool
) -> set[str]:
    product_group_paths(groups)
    allowed = set(selected)
    if missing := allowed.difference(group.key for group in groups):
        raise ValueError(
            f"Не найдены выбранные группы: {len(missing)}. "
            "Откройте ассортимент и обновите список."
        )
    if include_subgroups:
        children: dict[str, list[str]] = {}
        for group in groups:
            children.setdefault(group.parent, []).append(group.key)
        pending = list(allowed)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in allowed:
                    allowed.add(child)
                    pending.append(child)
    return allowed


def product_group_paths(groups: Sequence[ProductGroup]) -> dict[str, str]:
    by_key = {group.key: group for group in groups}
    paths: dict[str, str] = {}
    for group in groups:
        remaining: list[ProductGroup] = []
        seen: set[str] = set()
        key = group.key
        while key in by_key and key not in paths:
            if key in seen:
                raise ValueError("1С вернула циклическую иерархию групп товаров.")
            seen.add(key)
            current = by_key[key]
            remaining.append(current)
            key = current.parent
        path = paths.get(key, "")
        for current in reversed(remaining):
            path = f"{path} / {current.title}" if path else current.title
            paths[current.key] = path
    return paths


def products_in_groups(rows: list[Row], allowed_groups: set[str]) -> list[Row]:
    products: list[Row] = []
    for row in rows:
        if row["IsFolder"] is not False:
            raise ValueError("1С вернула группу вместо товара.")
        if _parent_key(row) in allowed_groups:
            products.append(row)
    return products


def _parent_key(row: Row) -> str:
    value = row["Parent_Key"]
    return EMPTY_GUID if value is None else str(UUID(product_key(value)))


async def read_catalog(
    infobase: Infobase,
    profile: Profile,
    *,
    trace: Trace | None = None,
    timezone: str | None = None,
    cutoff: datetime | None = None,
) -> CatalogResult:
    issues: list[CatalogIssue] = []
    with step(trace, "Чтение номенклатуры"):
        rows = await read_catalog_products(infobase, profile, issues)
    excluded: dict[str, str] = {}
    if profile.excluded_products:
        excluded_keys = set(profile.excluded_products)
        included = []
        for row in rows:
            key = str(UUID(product_key(row["Ref_Key"])))
            if key in excluded_keys:
                excluded[key] = str(row[profile.name])
            else:
                included.append(row)
        rows = included
        if excluded and not rows:
            raise ValueError(
                f"После исключений не осталось товаров для выгрузки. "
                f"Исключено вручную: {len(excluded)}."
            )
    entries: list[tuple[str, Row]] = []
    unf_price = profile.prices is not None and is_unf_price_register(
        profile.prices.entity
    )
    if profile.product_key:
        for row in rows:
            raw_key = row.get(profile.product_key)
            try:
                key = product_key(raw_key)
                if profile.exchange_rule or profile.sku_as_plu or unf_price:
                    key = str(UUID(key))
            except ValueError:
                issues.append(
                    CatalogIssue(
                        "product_key_invalid",
                        "Ключ товара",
                        "Не удалось связать карточку с регистрами 1С.",
                        str(row.get(profile.name) or ""),
                        str(row.get("Ref_Key") or ""),
                        repr(raw_key),
                        remedy="Проверьте поле ключа товара в сопоставлении 1С.",
                    )
                )
            else:
                entries.append((key, row))
    else:
        entries = [("", row) for row in rows]
    codes: dict[str, tuple[int, int]] = {}
    if profile.sku_as_plu and entries:
        with step(trace, "Чтение SKU"):
            names = {key: str(row.get(profile.name) or "") for key, row in entries}
            codes, sku_issues = sku_codes(
                await read_unf_skus(infobase, list(names)), names, profile.missing_sku
            )
            issues.extend(sku_issues)
    elif profile.exchange_rule and entries:
        with step(trace, "Чтение ПЛУ по правилу обмена"):
            codes, exchange_issues = await read_unf_codes(
                infobase,
                {key: str(row.get(profile.name) or "") for key, row in entries},
                profile.exchange_rule,
                fixed=profile.selected_products is not None,
                multiple_sku=profile.multiple_sku,
            )
            issues.extend(exchange_issues)
    prices: dict[str, object] = {}
    wrong_units: set[str] = set()
    future_only: set[str] = set()
    effective_periods: dict[str, datetime] = {}
    price_names = {
        key: row.get(profile.name)
        for key, row in entries
        if not (profile.sku_as_plu or profile.exchange_rule) or key in codes
    }
    if profile.prices and price_names:
        with step(trace, "Чтение и сопоставление цен"):
            prices, wrong_units = await read_prices(
                infobase,
                profile.prices,
                price_names,
                timezone=timezone,
                cutoff=cutoff,
                issues=issues,
                future_only=future_only,
                effective_periods=effective_periods,
            )

    with step(trace, "Проверка ассортимента"):
        result = validate_products(
            profile,
            entries,
            codes,
            prices,
            wrong_units,
            issues=issues,
            total=len(profile.selected_products)
            if profile.selected_products is not None
            else len(rows),
            future_only=future_only,
            effective_periods=effective_periods,
        )
        result = replace(
            result,
            excluded=tuple(excluded.values()),
            inactive_exclusions=len(profile.excluded_products) - len(excluded),
        )
    if trace:
        trace.note(f"Готово товаров: {len(result.products)}.")
        if result.skipped:
            trace.note(f"Пропущено товаров: {len(result.skipped)}.", level="WARNING")
        for issue in result.issues:
            trace.note(issue.message(), level="WARNING")
    return result


def shelf_life_days(profile: Profile, row: Row) -> int | None:
    field, unit_field = profile.shelf_life_field, profile.shelf_life_unit_field
    if not field or field not in row or (unit_field and unit_field not in row):
        return None
    value = row[field]
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    amount = bounded_integer(value, "Срок годности", MAX_SHELF_LIFE_DAYS, minimum=0)
    if amount == 0:
        return 0
    unit = row[unit_field] if unit_field else profile.shelf_life_unit
    match unit:
        case "День" | "Сутки" | "days":
            days = amount
        case "Месяц" | "months":
            days = amount * 30
        case _:
            raise ValueError(f"Не поддерживается единица срока годности: {unit!r}.")
    return bounded_integer(days, "Срок годности в днях", MAX_SHELF_LIFE_DAYS)


def label_description(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Описание товара должно быть текстом.")
    return value


def _price_for_product(
    profile: Profile, price: object, wrong_unit: bool, future_only: bool
) -> tuple[int | None, str]:
    if wrong_unit and profile.prices:
        if profile.prices.skip_wrong_unit:
            return None, "цена указана не за килограмм"
        raise ValueError("Цена указана не за килограмм.")
    legacy_zero = profile.missing_price is MissingPrice.ZERO
    if price is None or (isinstance(price, str) and not price.strip()):
        reason = (
            "не найдена цена по выбранному виду и отбору"
            if profile.prices
            else "не указана цена за кг"
        )
        if future_only:
            reason += " — опубликована только будущая цена"
        if not legacy_zero:
            if profile.missing_price is MissingPrice.SKIP:
                return None, reason
            raise ValueError(f"{reason.capitalize()}.")
        price = 0
    return price_to_kopecks(
        price, allow_zero=legacy_zero or profile.allow_zero_price
    ), ""


def validate_products(
    profile: Profile,
    entries: Sequence[tuple[str, Row]],
    codes: dict[str, tuple[int, int]],
    prices: dict[str, object],
    wrong_units: set[str],
    *,
    issues: list[CatalogIssue] | None = None,
    total: int | None = None,
    future_only: set[str] | None = None,
    effective_periods: Mapping[str, datetime] | None = None,
) -> CatalogResult:
    products: list[Product] = []
    price_periods: list[tuple[int, str]] = []
    problems = list(issues or ())
    skipped = [
        f"«{issue.product}»: нет назначения ПЛУ в правиле УНФ."
        if issue.code == "exchange_plu_missing"
        else issue.message()
        for issue in problems
        if issue.action == "skip"
    ]
    unassigned = {
        issue.product_key
        for issue in problems
        if issue.category == "assignment" and issue.action != "warning"
    }
    skipped_assignments = {
        issue.product_key
        for issue in problems
        if issue.action == "skip" and issue.category == "assignment"
    }
    price_problem_keys = {
        issue.product_key for issue in problems if issue.category == "price"
    }
    identifiers: dict[tuple[str, int], list[str]] = {}
    for number, (key, row) in enumerate(entries, start=1):
        if key in skipped_assignments:
            continue
        raw_name = row.get(profile.name)
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        reference = str(row.get("Ref_Key") or key)
        display_name = name or f"№{number}"

        def checked[T](
            issue_code: IssueCode,
            field: str,
            value: object,
            convert: Callable[[], T],
            remedy: str,
            *,
            product: str = display_name,
            product_ref: str = reference,
        ) -> T | None:
            try:
                return convert()
            except ValueError as error:
                problems.append(
                    CatalogIssue(
                        issue_code,
                        field,
                        str(error),
                        product,
                        product_ref,
                        repr(value)[:160],
                        remedy=remedy,
                    )
                )
                return None

        before = len(problems)
        plu, code = None, None
        if profile.plu and profile.code:
            raw_plu, raw_code = row.get(profile.plu), row.get(profile.code)
            plu = checked(
                "plu_invalid",
                "ПЛУ",
                raw_plu,
                partial(bounded_integer, raw_plu, "ПЛУ", 65535),
                "Исправьте ПЛУ в 1С или проверьте сопоставление полей.",
            )
            code = checked(
                "item_code_invalid",
                "Код для этикетки",
                raw_code,
                partial(bounded_integer, raw_code, "Код товара", 999999),
                "Проверьте код, по которому РМК распознаёт товар.",
            )
        elif key in codes:
            plu, code = codes[key]
        elif key not in unassigned:
            problems.append(
                CatalogIssue(
                    "sku_missing",
                    "SKU",
                    "Не найден SKU без характеристики и партии.",
                    display_name,
                    reference,
                    remedy="Проверьте назначение SKU в 1С.",
                )
            )
        for field, value in (("ПЛУ", plu), ("Код товара", code)):
            if value is not None:
                label = f"{display_name} ({reference})" if reference else display_name
                identifiers.setdefault((field, value), []).append(label)

        label_name = name
        if not name:
            problems.append(
                CatalogIssue(
                    "name_missing",
                    "Название",
                    "Не указано наименование.",
                    display_name,
                    reference,
                    remedy="Заполните название в карточке 1С.",
                )
            )
        else:
            if profile.shorten_names and len(name) > LABEL_NAME_LENGTH:
                label_name = name[: LABEL_NAME_LENGTH - 3].rstrip() + "..."
                problems.append(
                    CatalogIssue(
                        "name_shortened",
                        "Название",
                        f"На этикетке: «{label_name}».",
                        display_name,
                        reference,
                        action="warning",
                    )
                )
            checked(
                "name_invalid",
                "Название",
                name,
                partial(label_lines, Product(plu or 0, code or 0, label_name, 0)),
                "Проверьте символы и длину названия для этикетки.",
            )

        price_kopecks = None
        if key not in price_problem_keys and not (profile.prices and key in unassigned):
            price = prices.get(key) if profile.prices else row.get(profile.price or "")
            checked_price = checked(
                "price_invalid",
                "Цена за кг",
                price,
                partial(
                    _price_for_product,
                    profile,
                    price,
                    key in wrong_units,
                    future_only is not None and key in future_only,
                ),
                "Проверьте актуальную цену, её единицу и правила выгрузки.",
            )
            if checked_price is not None:
                price_kopecks, reason = checked_price
                if reason:
                    skipped.append(f"ПЛУ {plu} «{display_name}»: {reason}")
                    problems.append(
                        CatalogIssue(
                            "price_skipped",
                            "Цена за кг",
                            f"{reason.capitalize()}.",
                            display_name,
                            reference,
                            action="skip",
                            plu=plu,
                        )
                    )
                elif profile.missing_price is MissingPrice.ZERO and (
                    price is None or (isinstance(price, str) and not price.strip())
                ):
                    problems.append(
                        CatalogIssue(
                            "price_zero_substitution",
                            "Цена за кг",
                            "Цена отсутствует: по прежнему правилу будет записано 0,00 ₽/кг.",
                            display_name,
                            reference,
                            action="warning",
                            plu=plu,
                        )
                    )

        shelf_life = checked(
            "shelf_life_invalid",
            "Срок годности",
            (
                row.get(profile.shelf_life_field or ""),
                row.get(profile.shelf_life_unit_field or ""),
            ),
            partial(shelf_life_days, profile, row),
            "Проверьте срок и единицу измерения в карточке или сопоставлении 1С.",
        )
        unit = (
            row.get(profile.shelf_life_unit_field)
            if profile.shelf_life_unit_field
            else profile.shelf_life_unit
        )
        if shelf_life and unit in ("Месяц", "months"):
            problems.append(
                CatalogIssue(
                    "shelf_life_months_converted",
                    "Срок годности",
                    f"{row.get(profile.shelf_life_field or '')} мес. → {shelf_life} дн.",
                    display_name,
                    reference,
                    action="warning",
                )
            )
        description = None
        description_field = profile.description_field
        if description_field and description_field in row:
            raw_description = row[description_field]
            description = checked(
                "description_invalid",
                "Описание",
                raw_description,
                partial(label_description, raw_description),
                "Выберите текстовое поле или исправьте описание в 1С.",
            )
        if (
            plu is not None
            and code is not None
            and price_kopecks is not None
            and all(issue.action == "warning" for issue in problems[before:])
        ):
            products.append(
                Product(plu, code, label_name, price_kopecks, shelf_life, description)
            )
            if effective_periods and key in effective_periods:
                price_periods.append((plu, effective_periods[key].isoformat()))

    for (field, value), names in identifiers.items():
        if len(names) > 1:
            problems.append(
                CatalogIssue(
                    "duplicate_identifier",
                    field,
                    f"Повторяется {field} {value}.",
                    "; ".join(names),
                    remedy="Назначьте каждому товару свой ПЛУ и код этикетки в 1С.",
                )
            )
    checked_count = total if total is not None else len(entries)
    if any(issue.action == "block" for issue in problems):
        raise CatalogValidationError(checked_count, problems)
    if not products and skipped:
        reason = (
            "Нет товаров с ценой за кг."
            if all(
                issue.category == "price"
                for issue in problems
                if issue.action == "skip"
            )
            else "После проверок не осталось товаров для выгрузки."
        )
        raise CatalogValidationError(
            checked_count,
            problems,
            summary=f"{reason} Пропущено товаров: {len(skipped)}.",
        )
    return CatalogResult(
        validate_catalog(products),
        skipped,
        issues=tuple(problems),
        price_periods=tuple(price_periods),
    )
