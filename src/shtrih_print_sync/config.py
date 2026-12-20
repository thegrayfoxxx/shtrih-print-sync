"""Настройки технического запуска; секреты передаются через окружение."""

import json
import os
import tomllib
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .catalog import bounded_integer

DEFAULT_SOURCE_ID = "default"


def write_json(path: Path, data: Mapping[str, object]) -> None:
    file = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temporary = Path(file.name)
    try:
        with file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Source:
    server: str
    publication: str
    username_env: str
    password_env: str
    timezone: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class Prices:
    entity: str
    product_key: str
    value: str
    filter: str | None
    period: str | None = None
    skip_wrong_unit: bool = False


class MissingPrice(StrEnum):
    STOP = "stop"
    SKIP = "skip"
    ZERO = "zero"


@dataclass(frozen=True)
class Profile:
    entity: str
    filter: str
    plu: str | None
    code: str | None
    name: str
    price: str | None
    product_key: str | None
    prices: Prices | None
    exchange_rule: str | None = None
    shorten_names: bool = False
    sku_as_plu: bool = False
    selected_products: tuple[str, ...] | None = None
    title: str | None = None
    missing_price: MissingPrice = MissingPrice.STOP
    source_id: str = DEFAULT_SOURCE_ID


class ScaleTransport(StrEnum):
    UDP = "udp"
    DRIVER = "driver"


DEFAULT_UDP_READ_RETRIES = 1
MAX_UDP_READ_RETRIES = 5


@dataclass(frozen=True)
class Scale:
    name: str
    host: str
    port: int
    local_port: int
    password_env: str
    profile: str
    transport: ScaleTransport = ScaleTransport.UDP
    timeout: float = 1.0
    batch_upload: bool = False
    fast_load: bool = False
    lookup_new_plu_only: bool = False
    udp_read_retries: int = DEFAULT_UDP_READ_RETRIES
    upload_descriptions: bool = False
    verify_item_code: bool = True
    verify_plu: bool = True
    verify_messages: bool = True


@dataclass(frozen=True)
class ScaleGroup:
    name: str
    members: tuple[str, ...]


@dataclass(frozen=True)
class Settings:
    sources: dict[str, Source]
    profiles: dict[str, Profile]
    scales: dict[str, Scale]
    scale_groups: dict[str, ScaleGroup] = field(default_factory=dict)

    @property
    def source(self) -> Source:
        """Единственный источник для прежних вызовов интерфейса."""
        if len(self.sources) != 1:
            raise ValueError(
                "Свойство source доступно только при одном настроенном источнике 1С."
            )
        return next(iter(self.sources.values()))


def required(table: Mapping[str, object], key: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Укажите настройку «{key}».")
    return value.strip()


def identifier(table: Mapping[str, object], key: str) -> str:
    value = required(table, key)
    if not value.isidentifier():
        raise ValueError(
            f"«{key}»: ожидается имя ресурса, поля или переменной окружения."
        )
    return value


def section(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"Укажите раздел «{label}».")
    return value


def secret(variable: str) -> str:
    value = os.environ.get(variable)
    if not value:
        raise ValueError(f"Не задана переменная окружения {variable}.")
    return value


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
    url = urlsplit(required(table, "url"))
    publication = url.path.strip("/").removesuffix("/odata/standard.odata")
    if (
        not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not publication
        or publication == "odata/standard.odata"
        or (
            url.scheme != "https"
            and not (
                url.scheme == "http"
                and url.hostname in {"127.0.0.1", "localhost", "::1"}
            )
        )
    ):
        raise ValueError(
            "Укажите HTTPS-адрес публикации 1С без логина, пароля и параметров."
        )
    return Source(
        f"{url.scheme}://{url.netloc}",
        publication,
        identifier(table, "username_env"),
        identifier(table, "password_env"),
        load_timezone(table),
        required(table, "title") if "title" in table else None,
    )


def normalize_sources(data: Mapping[str, object]) -> dict[str, object]:
    """Привести настройки к формату с явными источниками 1С.

    Функция не изменяет переданные данные и ничего не записывает на диск.
    Прежний одиночный раздел ``source`` переносится в ``sources.default``.
    Каждому профилю явно назначается поле ``source``. Если источник один,
    он назначается профилям без поля ``source`` — это сохраняет старый
    формат и однозначные новые настройки. При нескольких источниках поле
    обязательно. Пустой раздел источника допускается для ещё не
    настроенных локальных параметров.
    """
    if not isinstance(data, Mapping):
        raise ValueError("Настройки должны быть объектом.")
    normalized = dict(deepcopy(dict(data)))
    has_legacy = "source" in normalized
    has_sources = "sources" in normalized
    if has_legacy and has_sources:
        raise ValueError(
            "Нельзя одновременно указывать разделы «source» и «sources»."
        )
    if has_legacy:
        legacy = normalized.pop("source")
        if not isinstance(legacy, Mapping):
            raise ValueError("Укажите раздел «source».")
        raw_sources: dict[str, object] = (
            {DEFAULT_SOURCE_ID: dict(legacy)} if legacy else {}
        )
    elif has_sources:
        raw = normalized.get("sources")
        if not isinstance(raw, Mapping):
            raise ValueError("Укажите раздел «sources».")
        raw_sources = {}
        for source_id, value in raw.items():
            if not isinstance(source_id, str) or not source_id.strip():
                raise ValueError(
                    "Источник 1С: идентификатор должен быть непустой строкой."
                )
            if not isinstance(value, Mapping):
                raise ValueError(f"Укажите раздел «sources.{source_id}».")
            raw_sources[source_id] = dict(value)
    else:
        raw_sources = {}
    normalized["sources"] = raw_sources

    profiles = normalized.get("profiles", {})
    if not isinstance(profiles, Mapping):
        raise ValueError("Укажите раздел «profiles».")
    bound_profiles: dict[str, object] = {}
    for profile_id, value in profiles.items():
        if not isinstance(value, Mapping):
            raise ValueError(f"Укажите раздел «{profile_id}».")
        profile = dict(value)
        if "source" in profile:
            bound = profile["source"]
            if not isinstance(bound, str) or not bound.strip():
                raise ValueError(
                    f"Профиль «{profile_id}»: укажите идентификатор источника 1С."
                )
            source_id = bound.strip()
        elif len(raw_sources) == 1:
            source_id = next(iter(raw_sources))
        else:
            raise ValueError(
                f"Профиль «{profile_id}»: укажите источник 1С в поле «source»."
            )
        if source_id not in raw_sources:
            raise ValueError(
                f"Профиль «{profile_id}»: источник 1С «{source_id}» не найден."
            )
        profile["source"] = source_id
        bound_profiles[profile_id] = profile
    normalized["profiles"] = bound_profiles
    return normalized


def load_price_policies(
    table: Mapping[str, object], prices: Mapping[str, object]
) -> tuple[MissingPrice, bool]:
    # Профили 0.4.0: missing_kg_price управлял и пропусками, и единицей цены.
    legacy_zero = table.get("upload_zero_price", False)
    if not isinstance(legacy_zero, bool):
        raise ValueError("Настройка «upload_zero_price» должна быть true или false.")
    legacy_skip = "missing_kg_price" in prices
    if legacy_skip and required(prices, "missing_kg_price") != "skip":
        raise ValueError("Для настройки «missing_kg_price» допустимо значение skip.")

    if "missing_price" in table:
        try:
            missing = MissingPrice(required(table, "missing_price"))
        except ValueError:
            raise ValueError(
                "Для настройки «missing_price» допустимы stop, skip и zero."
            ) from None
    elif legacy_zero:
        missing = MissingPrice.ZERO
    elif legacy_skip:
        missing = MissingPrice.SKIP
    else:
        missing = MissingPrice.STOP

    skip_wrong_unit = legacy_skip
    if "wrong_unit_price" in prices:
        wrong_unit = required(prices, "wrong_unit_price")
        if wrong_unit not in {"stop", "skip"}:
            raise ValueError("Для настройки «wrong_unit_price» допустимы stop и skip.")
        skip_wrong_unit = wrong_unit == "skip"
    return missing, skip_wrong_unit


def load_profile(table: Mapping[str, object]) -> Profile:
    prices = None
    price = None
    product_key = None
    exchange_rule = None
    selected_products = None
    source_id = required(table, "source") if "source" in table else DEFAULT_SOURCE_ID
    data = section(table["prices"], "prices") if "prices" in table else {}
    missing_price, skip_wrong_unit = load_price_policies(table, data)
    if "selected_products" in table:
        selection = table["selected_products"]
        if not isinstance(selection, list) or not selection:
            raise ValueError("Отметьте хотя бы один товар.")
        if any(not isinstance(key, str) for key in selection):
            raise ValueError("В выборе товаров найден неверный идентификатор.")
        try:
            selected_products = tuple(
                dict.fromkeys(str(UUID(key)) for key in selection)
            )
        except ValueError:
            raise ValueError(
                "В выборе товаров найден неверный идентификатор."
            ) from None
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
    return Profile(
        identifier(table, "entity"),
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
    )


def load_scale_groups(
    table: Mapping[str, object], scale_ids: set[str]
) -> dict[str, ScaleGroup]:
    """Группы «Мои весы»: порядок разделов и участников сохраняется."""
    groups: dict[str, ScaleGroup] = {}
    names: set[str] = set()
    for key, value in table.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(
                "Группа весов: идентификатор должен быть непустой строкой."
            )
        group = section(value, key)
        name = required(group, "name")
        normalized_name = name.casefold()
        if normalized_name in names:
            raise ValueError(f"Группа весов «{name}»: название уже используется.")
        names.add(normalized_name)
        members = group.get("members")
        if not isinstance(members, list):
            raise ValueError(f"Группа весов «{name}»: укажите список весов.")
        if any(not isinstance(member, str) or not member.strip() for member in members):
            raise ValueError(
                f"Группа весов «{name}»: найден неверный идентификатор весов."
            )
        unique_members = tuple(dict.fromkeys(members))
        for member in unique_members:
            if member not in scale_ids:
                raise ValueError(f"Группа весов «{name}»: весы «{member}» не найдены.")
        groups[key] = ScaleGroup(name, unique_members)
    return groups


def load_settings(path: Path) -> Settings:
    with path.open("rb") as file:
        return parse_settings(tomllib.load(file))


def parse_settings(data: Mapping[str, object]) -> Settings:
    normalized = normalize_sources(data)
    raw_sources = section(normalized.get("sources"), "sources")
    if not raw_sources:
        raise ValueError("Укажите хотя бы один источник 1С.")
    sources = {
        key: load_source(section(value, f"sources.{key}"))
        for key, value in raw_sources.items()
    }
    profiles = {
        key: load_profile(section(value, key))
        for key, value in section(normalized.get("profiles"), "profiles").items()
    }
    for key, profile in profiles.items():
        if profile.source_id not in sources:
            raise ValueError(
                f"Профиль «{key}»: источник 1С «{profile.source_id}» не найден."
            )
    scales: dict[str, Scale] = {}
    endpoints: set[tuple[str, int]] = set()
    raw_scales = section(normalized.get("scales", {}), "scales")
    for key, value in raw_scales.items():
        scale = section(value, key)
        enabled = scale.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"Весы «{key}»: enabled должно быть true или false.")
        batch_upload = scale.get("batch_upload", False)
        if not isinstance(batch_upload, bool):
            raise ValueError(f"Весы «{key}»: batch_upload должно быть true или false.")
        fast_load = scale.get("fast_load", False)
        if not isinstance(fast_load, bool):
            raise ValueError(f"Весы «{key}»: fast_load должно быть true или false.")
        upload_descriptions = scale.get("upload_descriptions", False)
        if not isinstance(upload_descriptions, bool):
            raise ValueError(
                f"Весы «{key}»: upload_descriptions должно быть true или false."
            )
        lookup_new_plu_only = scale.get("lookup_new_plu_only", False)
        if not isinstance(lookup_new_plu_only, bool):
            raise ValueError(
                f"Весы «{key}»: lookup_new_plu_only должно быть true или false."
            )
        verify_item_code = scale.get("verify_item_code", True)
        if not isinstance(verify_item_code, bool):
            raise ValueError(
                f"Весы «{key}»: verify_item_code должно быть true или false."
            )
        verify_plu = scale.get("verify_plu", True)
        verify_messages = scale.get("verify_messages", True)
        if not isinstance(verify_plu, bool) or not isinstance(verify_messages, bool):
            raise ValueError(
                f"Весы «{key}»: verify_plu и verify_messages должны быть true или false."
            )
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
        if not enabled:
            continue
        profile = required(scale, "profile")
        if profile not in profiles:
            raise ValueError(f"Весы «{key}»: профиль «{profile}» не найден.")
        address = IPv4Address(required(scale, "host"))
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
        if endpoint in endpoints:
            raise ValueError(
                f"Весы «{key}»: этот адрес уже назначен другому устройству."
            )
        endpoints.add(endpoint)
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
            raise ValueError(
                f"Весы «{key}»: таймаут должен быть числом секунд."
            ) from None
        if not 0.001 <= timeout <= 65.535:
            raise ValueError(
                f"Весы «{key}»: таймаут должен быть от 0.001 до 65.535 секунд."
            )
        scales[key] = Scale(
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
            verify_item_code=verify_item_code,
            verify_plu=verify_plu,
            verify_messages=verify_messages,
        )
    scale_groups = load_scale_groups(
        section(normalized.get("scale_groups", {}), "scale_groups"), set(raw_scales)
    )
    return Settings(sources, profiles, scales, scale_groups)
