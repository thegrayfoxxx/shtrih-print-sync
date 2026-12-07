"""Чтение опубликованного ассортимента и цен из 1С."""

from collections.abc import Mapping, Sequence

from python_1c_odata import Infobase

from .catalog import Product, bounded_integer, price_to_kopecks, validate_catalog
from .config import Profile

type Row = Mapping[str, object]

PAGE_SIZE = 200


async def read_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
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
    selected = tuple(dict.fromkeys((*metadata.keys, *fields)))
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
        raise ValueError("Пустой ключ товара для привязки цены.")
    return value


async def read_catalog(infobase: Infobase, profile: Profile) -> list[Product]:
    product_fields = [profile.plu, profile.code, profile.name]
    if profile.price:
        product_fields.append(profile.price)
    if profile.product_key:
        product_fields.append(profile.product_key)
    rows = await read_rows(infobase, profile.entity, product_fields, profile.filter)
    prices: dict[str, object] = {}
    if profile.prices and profile.product_key:
        source = profile.prices
        product_keys = {product_key(row[profile.product_key]) for row in rows}
        price_rows = await read_rows(
            infobase, source.entity, [source.product_key, source.value], source.filter
        )
        for row in price_rows:
            key = row[source.product_key]
            if not isinstance(key, str) or key not in product_keys:
                continue
            if key in prices:
                raise ValueError(
                    "Для одного товара найдено несколько цен. Проверьте отбор цен."
                )
            prices[key] = row[source.value]

    products: list[Product] = []
    for number, row in enumerate(rows, start=1):
        try:
            plu = bounded_integer(row[profile.plu], "ПЛУ", 65535)
            code = bounded_integer(row[profile.code], "Код товара", 999999)
            name = row[profile.name]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Не указано наименование.")
            price = row[profile.price] if profile.price else None
            if profile.product_key:
                price = prices.get(product_key(row[profile.product_key]))
            products.append(Product(plu, code, name.strip(), price_to_kopecks(price)))
        except ValueError as error:
            raise ValueError(f"Товар №{number} в выборке: {error}") from None
    return validate_catalog(products)
