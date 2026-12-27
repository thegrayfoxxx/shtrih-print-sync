"""Сборка проверенных моделей из отдельных разделов настроек."""

from collections.abc import Mapping
from functools import cache
from ipaddress import IPv4Address
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...catalog import bounded_integer
from ...domain.settings import (
    DEFAULT_SOURCE_ID,
    DEFAULT_UDP_READ_RETRIES,
    MAX_UDP_READ_RETRIES,
    UNF_CATALOG_ENTITY,
    UNF_DESCRIPTION_FIELD,
    UNF_SHELF_LIFE_FIELD,
    UNF_SHELF_LIFE_UNIT_FIELD,
    MissingSku,
    MultipleSku,
    Prices,
    Profile,
    Scale,
    ScaleTransport,
    Source,
)
from ...domain.validation import (
    flag,
    identifier,
    load_label_mapping,
    load_price_policies,
    publication_address,
    required,
    section,
)


@cache
def iana_timezone(name: str) -> ZoneInfo:
    """Часовой пояс IANA для дат цен без смещения."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"«source.timezone»: неизвестный часовой пояс «{name}». "
            "Укажите название IANA, например Europe/Moscow."
        ) from None


def load_timezone(table: Mapping[str, object]) -> str | None:
    value = table.get("timezone")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "«source.timezone»: укажите название часового пояса IANA, "
            "например Europe/Moscow."
        )
    name = value.strip()
    iana_timezone(name)
    return name


def load_source(table: Mapping[str, object]) -> Source:
    return Source(
        *publication_address(required(table, "url")),
        identifier(table, "username_env"),
        identifier(table, "password_env"),
        load_timezone(table),
        required(table, "title") if "title" in table else None,
    )


def _product_ids(
    value: object, empty_error: str, invalid_error: str
) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(empty_error)
    if any(not isinstance(key, str) for key in value):
        raise ValueError(invalid_error)
    try:
        return tuple(dict.fromkeys(str(UUID(key)) for key in value))
    except ValueError:
        raise ValueError(invalid_error) from None


def load_profile(table: Mapping[str, object], *, path: str = "profile") -> Profile:
    prices = None
    price = None
    product_key = None
    exchange_rule = None
    selected_products = None
    source_id = required(table, "source") if "source" in table else DEFAULT_SOURCE_ID
    mapping_id = required(table, "mapping") if "mapping" in table else ""
    price_kind_title = (
        required(table, "price_kind_title") if "price_kind_title" in table else None
    )
    data = section(table["prices"], "prices") if "prices" in table else {}
    missing_price, skip_wrong_unit = load_price_policies(table, data, path=path)
    allow_zero_price = flag(table, "allow_zero_price", path=path)
    excluded_products: tuple[str, ...] = ()
    if "selected_products" in table and "excluded_products" in table:
        raise ValueError("Выберите либо список товаров, либо список исключений.")
    if "selected_products" in table:
        selected_products = _product_ids(
            table["selected_products"],
            "Отметьте хотя бы один товар.",
            "В выборе товаров найден неверный идентификатор.",
        )
    if "excluded_products" in table:
        excluded_products = _product_ids(
            table["excluded_products"],
            "Отметьте хотя бы одно исключение или выберите все товары по отбору.",
            "В исключениях найден неверный идентификатор товара.",
        )
    product_groups: tuple[str, ...] = ()
    if "product_groups" in table:
        product_groups = _product_ids(
            table["product_groups"],
            "Выберите хотя бы одну группу товаров.",
            "В выборе групп найден неверный идентификатор.",
        )
    include_subgroups = flag(table, "include_subgroups", path=path)
    if include_subgroups and not product_groups:
        raise ValueError("Чтобы включить вложенные группы, выберите группы товаров.")
    sku_as_plu = "code_source" in table
    if sku_as_plu and required(table, "code_source") != "unf_sku":
        raise ValueError("Для настройки «code_source» допустимо значение unf_sku.")
    if sku_as_plu and "exchange_rule" in table:
        raise ValueError("Выберите один источник ПЛУ: SKU или правило УНФ.")
    if sku_as_plu or "exchange_rule" in table:
        if "plu" in table or "code" in table:
            raise ValueError("Выберите поля карточки или регистры УНФ для ПЛУ и кода.")
        product_key = identifier(table, "product_key")
    shorten_names = "long_names" in table
    if shorten_names and required(table, "long_names") != "shorten":
        raise ValueError("Для настройки «long_names» допустимо значение shorten.")
    if "exchange_rule" in table:
        try:
            exchange_rule = str(UUID(required(table, "exchange_rule")))
        except ValueError:
            raise ValueError(
                "Укажите идентификатор правила обмена УНФ (UUID)."
            ) from None
    if "prices" in table:
        if "price" in table:
            raise ValueError("Выберите поле цены в товаре или отдельный источник цен.")
        product_key = identifier(table, "product_key")
        prices = Prices(
            identifier(data, "entity"),
            identifier(data, "product_key"),
            identifier(data, "value"),
            required(data, "filter") if "filter" in data else None,
            identifier(data, "period") if "period" in data else None,
            skip_wrong_unit,
        )
    else:
        price = identifier(table, "price")
    entity = identifier(table, "entity")
    missing_sku = MissingSku.STOP
    if "missing_sku" in table:
        try:
            missing_sku = MissingSku(required(table, "missing_sku"))
        except ValueError:
            raise ValueError(
                "Для настройки «missing_sku» допустимы stop и skip."
            ) from None

    # Сохранённые профили до появления настройки выбирали SKU по назначению.
    multiple_sku = MultipleSku.ASSIGNED if exchange_rule else MultipleSku.STOP
    if "multiple_sku" in table:
        if not exchange_rule:
            raise ValueError(
                "Настройка «multiple_sku» требует правила УНФ «exchange_rule»."
            )
        try:
            multiple_sku = MultipleSku(table["multiple_sku"])
        except ValueError:
            raise ValueError(
                "Для настройки «multiple_sku» допустимы stop и assigned."
            ) from None

    label = load_label_mapping(table)
    description_field = (
        label.description if isinstance(label.description, str) else None
    )
    shelf_life_field = label.shelf_life if isinstance(label.shelf_life, str) else None
    shelf_life_unit_field = label.unit_field
    if entity == UNF_CATALOG_ENTITY and label.description is None:
        description_field = UNF_DESCRIPTION_FIELD
    if entity == UNF_CATALOG_ENTITY and label.shelf_life is None:
        shelf_life_field = UNF_SHELF_LIFE_FIELD
        shelf_life_unit_field = UNF_SHELF_LIFE_UNIT_FIELD

    return Profile(
        entity,
        required(table, "filter"),
        None if exchange_rule or sku_as_plu else identifier(table, "plu"),
        None if exchange_rule or sku_as_plu else identifier(table, "code"),
        identifier(table, "name"),
        price,
        product_key,
        prices,
        exchange_rule,
        shorten_names,
        sku_as_plu,
        selected_products,
        required(table, "title") if "title" in table else None,
        missing_price=missing_price,
        source_id=source_id,
        mapping_id=mapping_id,
        price_kind_title=price_kind_title,
        excluded_products=excluded_products,
        allow_zero_price=allow_zero_price,
        product_groups=product_groups,
        include_subgroups=include_subgroups,
        missing_sku=missing_sku,
        multiple_sku=multiple_sku,
        description_field=description_field,
        shelf_life_field=shelf_life_field,
        shelf_life_unit_field=shelf_life_unit_field,
        shelf_life_unit=label.unit,
        description_field_required=isinstance(label.description, str),
        shelf_life_field_required=isinstance(label.shelf_life, str),
    )


def load_scale(
    key: str, scale: Mapping[str, object], profiles: Mapping[str, object]
) -> Scale:
    path = f"scales.{key}"
    batch_upload = flag(scale, "batch_upload", path=path)
    fast_load = flag(scale, "fast_load", path=path)
    upload_descriptions = flag(scale, "upload_descriptions", path=path)
    upload_shelf_life = flag(scale, "upload_shelf_life", path=path, default=True)
    lookup_new_plu_only = flag(scale, "lookup_new_plu_only", path=path)
    verify_item_code = flag(scale, "verify_item_code", path=path, default=True)
    verify_plu = flag(scale, "verify_plu", path=path, default=True)
    verify_messages = flag(scale, "verify_messages", path=path, default=True)
    udp_read_retries = scale.get("udp_read_retries", DEFAULT_UDP_READ_RETRIES)
    if (
        isinstance(udp_read_retries, bool)
        or not isinstance(udp_read_retries, int)
        or not 0 <= udp_read_retries <= MAX_UDP_READ_RETRIES
    ):
        raise ValueError(
            f"Весы «{key}»: udp_read_retries должно быть целым числом "
            f"от 0 до {MAX_UDP_READ_RETRIES}."
        )
    profile = required(scale, "profile")
    if profile not in profiles:
        raise ValueError(f"Весы «{key}»: профиль «{profile}» не найден.")
    try:
        address = IPv4Address(required(scale, "host"))
    except ValueError:
        raise ValueError(f"Весы «{key}»: укажите корректный IPv4-адрес.") from None
    if (
        address.is_unspecified
        or address.is_multicast
        or address == IPv4Address("255.255.255.255")
    ):
        raise ValueError(f"Весы «{key}»: укажите индивидуальный IPv4-адрес.")
    endpoint = (
        str(address),
        bounded_integer(scale.get("port", 1111), "port", 65535),
    )
    try:
        transport = ScaleTransport(scale.get("transport", ScaleTransport.UDP))
    except ValueError:
        raise ValueError(
            f"Весы «{key}»: способ связи должен быть udp или driver."
        ) from None
    timeout_text = str(scale.get("timeout", 1.0))
    try:
        timeout = float(timeout_text)
    except (TypeError, ValueError):
        raise ValueError(f"Весы «{key}»: таймаут должен быть числом секунд.") from None
    if not 0.001 <= timeout <= 65.535:
        raise ValueError(
            f"Весы «{key}»: таймаут должен быть от 0.001 до 65.535 секунд."
        )
    return Scale(
        required(scale, "name"),
        *endpoint,
        bounded_integer(scale.get("local_port", 0), "local_port", 65535, minimum=0),
        identifier(scale, "password_env"),
        profile,
        transport,
        timeout,
        batch_upload=batch_upload,
        fast_load=fast_load,
        lookup_new_plu_only=lookup_new_plu_only,
        udp_read_retries=udp_read_retries,
        upload_descriptions=upload_descriptions,
        upload_shelf_life=upload_shelf_life,
        verify_item_code=verify_item_code,
        verify_plu=verify_plu,
        verify_messages=verify_messages,
    )
