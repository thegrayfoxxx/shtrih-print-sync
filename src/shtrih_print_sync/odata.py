"""Чтение опубликованного ассортимента и цен из 1С."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from uuid import UUID

from python_1c_odata import Infobase

from .catalog import (
    LABEL_NAME_LENGTH,
    MAX_SHELF_LIFE_DAYS,
    CatalogResult,
    Product,
    bounded_integer,
    price_to_kopecks,
    validate_catalog,
)
from .config import MissingPrice, Prices, Profile, iana_timezone
from .diagnostics import Trace, step

type Row = Mapping[str, object]

PAGE_SIZE = 200
UNF_CATALOG = "Catalog_Номенклатура"
UNF_PRICES = "InformationRegister_ЦеныНоменклатуры"
UNF_RULES = "Catalog_ПравилаОбменаСПодключаемымОборудованиемOffline"
UNF_SKU = "InformationRegister_КодыТоваровSKU"
UNF_PLU = "InformationRegister_КодыТоваровPLUНаОборудовании"
UNIT_CATALOG = "Catalog_КлассификаторЕдиницИзмерения"
SCALE_RULE_TYPE = "ВесыСПечатьюЭтикеток"
EMPTY_GUID = str(UUID(int=0))
UNF_SHELF_LIFE = "СрокГодности"
UNF_SHELF_LIFE_UNIT = "ЕдиницаИзмеренияСрокаГодности"
UNF_DESCRIPTION = "Комментарий"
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


async def read_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
    *,
    optional_fields: Sequence[tuple[str, ...]] = (),
) -> list[Row]:
    try:
        metadata = await infobase.entity_type_for_set(entity)
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None
    available = {field.name for field in metadata.properties}
    unknown = set(fields) - available
    if unknown:
        raise ValueError(
            f"{entity}: в OData отсутствуют поля {', '.join(sorted(unknown))}."
        )
    if not metadata.keys:
        raise ValueError(f"{entity}: у ресурса нет ключей для постраничного чтения.")

    raw_count = await infobase.get(f"{entity}/$count", odata_filter=odata_filter)
    if type(raw_count) is not int or raw_count < 0:
        raise ValueError(f"{entity}: 1С не вернула количество записей.")
    extra_fields: list[str] = []
    for group in optional_fields:
        if available.issuperset(group):
            extra_fields.extend(group)
    selected = tuple(dict.fromkeys((*metadata.keys, *fields, *extra_fields)))
    rows: list[Row] = []
    seen: set[tuple[object, ...]] = set()
    while len(rows) < raw_count:
        page = await infobase.get(
            entity,
            select=selected,
            odata_filter=odata_filter,
            orderby=",".join(metadata.keys),
            skip=len(rows),
            top=PAGE_SIZE,
        )
        if not isinstance(page, dict) or not isinstance(
            value := page.get("value"), list
        ):
            raise ValueError(f"{entity}: некорректный ответ 1С.")
        if not value or len(rows) + len(value) > raw_count:
            raise ValueError(
                f"{entity}: количество записей изменилось во время чтения."
            )
        for row in value:
            if not isinstance(row, dict) or any(field not in row for field in selected):
                raise ValueError(f"{entity}: 1С не вернула все запрошенные поля.")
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
    return await read_matching_rows(
        infobase,
        UNF_SKU,
        ["SKU", "Номенклатура_Key", "Характеристика_Key", "Партия_Key"],
        None,
        [f"Номенклатура_Key eq guid'{UUID(key)}'" for key in product_keys],
    )


def sku_codes(skus: Sequence[Row]) -> dict[str, tuple[int, int]]:
    codes: dict[str, tuple[int, int]] = {}
    for row in skus:
        if row["Характеристика_Key"] != EMPTY_GUID or row["Партия_Key"] != EMPTY_GUID:
            continue
        key = str(UUID(product_key(row["Номенклатура_Key"])))
        if key in codes:
            raise ValueError(
                "Для одного товара найдено несколько SKU без характеристики и партии."
            )
        sku = bounded_integer(row["SKU"], "SKU для номера ПЛУ", 65535)
        codes[key] = (sku, sku)
    return codes


async def read_unf_codes(
    infobase: Infobase, product_keys: Sequence[str], rule: str
) -> dict[str, tuple[int, int]]:
    if not await read_scale_rules(infobase, rule):
        raise ValueError("Выбранное правило обмена для весов не найдено или удалено.")
    skus = await read_unf_skus(infobase, product_keys)
    by_sku = {int(str(row["SKU"])): row for row in skus}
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
        variant = by_sku.get(sku)
        if variant is None:
            raise ValueError("УНФ вернула ПЛУ для незапрошенного SKU.")
        key = str(UUID(product_key(variant["Номенклатура_Key"])))
        if key in codes:
            raise ValueError(
                "В выбранном правиле УНФ у товара несколько назначений ПЛУ."
            )
        if any(
            variant[field] != EMPTY_GUID
            for field in ("Характеристика_Key", "Партия_Key")
        ):
            raise ValueError(
                "В выбранном правиле найден SKU с характеристикой или партией."
            )
        codes[key] = (bounded_integer(row["КодТовараPLU"], "ПЛУ", 65535), sku)
    if not codes:
        raise ValueError("В выбранном правиле обмена нет ПЛУ для товаров из отбора.")
    return codes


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


async def read_prices(
    infobase: Infobase,
    source: Prices,
    names: Mapping[str, object],
    *,
    timezone: str | None = None,
    cutoff: datetime | None = None,
) -> tuple[dict[str, object], set[str]]:
    fields = [source.product_key, source.value]
    unf = source.entity == UNF_PRICES and source.period is not None
    if source.period:
        fields.append(source.period)
    if unf:
        fields.extend(
            ("Характеристика_Key", "ЕдиницаИзмерения", "ЕдиницаИзмерения_Type")
        )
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
                raise ValueError(
                    "Для одного товара найдено несколько цен. Проверьте отбор цен."
                )
        else:
            period = price_period(row[source.period], timezone=timezone)
            if (cutoff is not None and period > cutoff) or (
                key in periods and period < periods[key]
            ):
                continue
            if periods.get(key) == period:
                ties.add(key)
                continue
            ties.discard(key)
            periods[key] = period
        latest[key] = row
    if ties:
        raise ValueError(
            "На последнюю дату у товара несколько цен. Проверьте отбор цен."
        )
    wrong_units: set[str] = set()
    if unf and latest:
        units = await read_rows(infobase, UNIT_CATALOG, ["Ref_Key"], "Code eq '166'")
        kilos = {str(row["Ref_Key"]).lower() for row in units}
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
        if wrong_units and not source.skip_wrong_unit:
            examples = ", ".join(sorted(str(names[key]) for key in wrong_units)[:5])
            raise ValueError(
                f"Последняя цена указана не за килограмм у товаров "
                f"({len(wrong_units)}): {examples}."
            )
    return {key: row[source.value] for key, row in latest.items()}, wrong_units


async def read_catalog_products(infobase: Infobase, profile: Profile) -> list[Row]:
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
    optional_fields = (
        ((UNF_SHELF_LIFE, UNF_SHELF_LIFE_UNIT), (UNF_DESCRIPTION,))
        if profile.entity == UNF_CATALOG
        else ()
    )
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
        _check_selected_products(rows, profile.selected_products)
    return rows


def _check_selected_products(rows: list[Row], selected: tuple[str, ...]) -> None:
    selection = set(selected)
    found = {str(UUID(product_key(row["Ref_Key"]))) for row in rows}
    if found - selection:
        raise ValueError("1С вернула товары вне сохранённого выбора.")
    if missing := selection - found:
        raise ValueError(
            f"Не найдены выбранные товары: {len(missing)}. "
            "Откройте ассортимент и обновите список."
        )


async def read_product_groups(
    infobase: Infobase, entity: str, name: str
) -> list[ProductGroup]:
    try:
        metadata = await infobase.entity_type_for_set(entity)
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None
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
    with step(trace, "Чтение номенклатуры"):
        rows = await read_catalog_products(infobase, profile)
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
    unf_price = (
        profile.prices is not None
        and profile.prices.period is not None
        and profile.prices.entity == UNF_PRICES
    )
    if profile.product_key:
        for row in rows:
            key = product_key(row[profile.product_key])
            if profile.exchange_rule or profile.sku_as_plu or unf_price:
                key = str(UUID(key))
            entries.append((key, row))
    else:
        entries = [("", row) for row in rows]
    codes: dict[str, tuple[int, int]] = {}
    unassigned: list[str] = []
    if profile.sku_as_plu:
        with step(trace, "Чтение SKU"):
            codes = sku_codes(
                await read_unf_skus(
                    infobase, list(dict.fromkeys(key for key, _ in entries))
                )
            )
    elif profile.exchange_rule:
        with step(trace, "Чтение ПЛУ по правилу обмена"):
            codes = await read_unf_codes(
                infobase,
                list(dict.fromkeys(key for key, _ in entries)),
                profile.exchange_rule,
            )
        if profile.selected_products is not None and any(
            key not in codes for key, _ in entries
        ):
            raise ValueError(
                "У выбранных товаров нет ПЛУ в правиле УНФ этого старого ассортимента."
            )
        unassigned = [
            f"«{row[profile.name]}»: нет назначения ПЛУ в правиле УНФ."
            for key, row in entries
            if key not in codes
        ]
        entries = [(key, row) for key, row in entries if key in codes]
    prices: dict[str, object] = {}
    wrong_units: set[str] = set()
    if profile.prices and entries:
        with step(trace, "Чтение и сопоставление цен"):
            prices, wrong_units = await read_prices(
                infobase,
                profile.prices,
                {key: row[profile.name] for key, row in entries},
                timezone=timezone,
                cutoff=cutoff,
            )

    with step(trace, "Проверка ассортимента"):
        result = validate_products(profile, entries, codes, prices, wrong_units)
        result = CatalogResult(
            result.products,
            [*result.skipped, *unassigned],
            tuple(excluded.values()),
            len(profile.excluded_products) - len(excluded),
        )
    if trace:
        trace.note(f"Готово товаров: {len(result.products)}.")
        if result.skipped:
            trace.note(f"Пропущено товаров: {len(result.skipped)}.", level="WARNING")
    return result


def unf_shelf_life_days(row: Row) -> int | None:
    if UNF_SHELF_LIFE not in row or UNF_SHELF_LIFE_UNIT not in row:
        return None
    amount = bounded_integer(
        row[UNF_SHELF_LIFE], "Срок годности", MAX_SHELF_LIFE_DAYS, minimum=0
    )
    if amount == 0:
        return 0
    unit = row[UNF_SHELF_LIFE_UNIT]
    match unit:
        case "День" | "Сутки":
            days = amount
        case "Месяц":
            days = amount * 30
        case _:
            raise ValueError(f"Не поддерживается единица срока годности: {unit!r}.")
    return bounded_integer(days, "Срок годности в днях", MAX_SHELF_LIFE_DAYS)


def validate_products(
    profile: Profile,
    entries: list[tuple[str, Row]],
    codes: dict[str, tuple[int, int]],
    prices: dict[str, object],
    wrong_units: set[str],
) -> CatalogResult:
    products: list[Product] = []
    skipped: list[str] = []
    for number, (key, row) in enumerate(entries, start=1):
        name = row[profile.name]
        try:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Не указано наименование.")
            if profile.plu and profile.code:
                plu = bounded_integer(row[profile.plu], "ПЛУ", 65535)
                code = bounded_integer(row[profile.code], "Код товара", 999999)
            else:
                if key not in codes:
                    raise ValueError("Не найден SKU без характеристики и партии.")
                plu, code = codes[key]
            price = prices.get(key) if profile.prices else row.get(profile.price or "")
            if profile.prices and key in wrong_units:
                if not profile.prices.skip_wrong_unit:
                    raise ValueError("Цена указана не за килограмм.")
                skipped.append(
                    f"ПЛУ {plu} «{name.strip()}»: цена указана не за килограмм"
                )
                continue
            legacy_zero = profile.missing_price is MissingPrice.ZERO
            if price is None or (isinstance(price, str) and not price.strip()):
                reason = (
                    "не найдена цена по выбранному виду и отбору"
                    if profile.prices
                    else "не указана цена за кг"
                )
                if legacy_zero:
                    price = 0
                elif profile.missing_price is MissingPrice.SKIP:
                    skipped.append(f"ПЛУ {plu} «{name.strip()}»: {reason}")
                    continue
                else:
                    raise ValueError(f"{reason.capitalize()}.")
            label_name = name.strip()
            if profile.shorten_names and len(label_name) > LABEL_NAME_LENGTH:
                label_name = label_name[: LABEL_NAME_LENGTH - 3].rstrip() + "..."
            shelf_life = None
            description = None
            if profile.entity == UNF_CATALOG:
                shelf_life = unf_shelf_life_days(row)
                if UNF_DESCRIPTION in row:
                    value = row[UNF_DESCRIPTION]
                    if value is not None and not isinstance(value, str):
                        raise ValueError("Описание товара должно быть текстом.")
                    description = value if value is not None else ""
            products.append(
                Product(
                    plu,
                    code,
                    label_name,
                    price_to_kopecks(
                        price, allow_zero=legacy_zero or profile.allow_zero_price
                    ),
                    shelf_life,
                    description,
                )
            )
        except ValueError as error:
            label = (
                f"«{name.strip()}»"
                if isinstance(name, str) and name.strip()
                else f"№{number}"
            )
            raise ValueError(f"Товар {label}: {error}") from None
    if not products and skipped:
        raise ValueError(
            "Нет товаров с ценой за кг. "
            + CatalogResult(products, skipped).skip_summary()
        )
    return CatalogResult(validate_catalog(products), skipped)
