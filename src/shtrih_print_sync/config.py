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
UNF_CATALOG_ENTITY = "Catalog_Номенклатура"
UNF_DESCRIPTION_FIELD = "Комментарий"
UNF_SHELF_LIFE_FIELD = "СрокГодности"
UNF_SHELF_LIFE_UNIT_FIELD = "ЕдиницаИзмеренияСрокаГодности"
SHELF_LIFE_UNITS = frozenset({"days", "months"})
MAPPING_TECHNICAL_FIELDS = (
    "entity",
    "plu",
    "code",
    "name",
    "price",
    "product_key",
    "code_source",
    "exchange_rule",
    "description_field",
    "shelf_life_field",
    "shelf_life_unit_field",
    "shelf_life_unit",
)
MAPPING_PRICE_FIELDS = ("entity", "product_key", "value", "period")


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


class MissingSku(StrEnum):
    STOP = "stop"
    SKIP = "skip"


class MultipleSku(StrEnum):
    STOP = "stop"
    ASSIGNED = "assigned"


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
    mapping_id: str = ""
    price_kind_title: str | None = None
    excluded_products: tuple[str, ...] = ()
    allow_zero_price: bool = False
    product_groups: tuple[str, ...] = ()
    include_subgroups: bool = False
    missing_sku: MissingSku = MissingSku.STOP
    description_field: str | None = None
    shelf_life_field: str | None = None
    shelf_life_unit_field: str | None = None
    shelf_life_unit: str | None = None
    description_field_required: bool = False
    shelf_life_field_required: bool = False
    multiple_sku: MultipleSku = MultipleSku.STOP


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
    upload_shelf_life: bool = True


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
    disabled_scale_errors: dict[str, str] = field(default_factory=dict)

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


def _optional_odata_field(table: Mapping[str, object], key: str) -> str | bool | None:
    """Имя поля OData, false для явного отключения или отсутствие настройки."""
    if key not in table:
        return None
    value = table[key]
    if value is False:
        return False
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.strip().isidentifier()
    ):
        raise ValueError(f"«{key}»: ожидается имя поля OData или false.")
    return value.strip()


def _odata_field_name(table: Mapping[str, object], key: str) -> str | None:
    if key not in table:
        return None
    value = table[key]
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.strip().isidentifier()
    ):
        raise ValueError(f"«{key}»: ожидается имя поля OData.")
    return value.strip()


def _fixed_shelf_life_unit(table: Mapping[str, object]) -> str | None:
    if "shelf_life_unit" not in table:
        return None
    value = table["shelf_life_unit"]
    if not isinstance(value, str) or value.strip() not in SHELF_LIFE_UNITS:
        raise ValueError("Для настройки «shelf_life_unit» допустимы days и months.")
    return value.strip()


@dataclass(frozen=True)
class LabelMapping:
    description: str | bool | None
    shelf_life: str | bool | None
    unit_field: str | None
    unit: str | None


def load_label_mapping(table: Mapping[str, object]) -> LabelMapping:
    description = _optional_odata_field(table, "description_field")
    shelf_life = _optional_odata_field(table, "shelf_life_field")
    unit_field = _odata_field_name(table, "shelf_life_unit_field")
    unit = _fixed_shelf_life_unit(table)
    if isinstance(shelf_life, str):
        if (unit_field is None) == (unit is None):
            raise ValueError(
                "Для настройки «shelf_life_field» укажите ровно одну единицу "
                "срока годности: поле «shelf_life_unit_field» или «shelf_life_unit»."
            )
    elif unit_field is not None or unit is not None:
        raise ValueError(
            "Настройки «shelf_life_unit_field» и «shelf_life_unit» допустимы "
            "только вместе с явно указанным полем «shelf_life_field»."
        )
    return LabelMapping(description, shelf_life, unit_field, unit)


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


def publication_address(value: str) -> tuple[str, str]:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Адрес публикации 1С содержит недопустимые символы.")
    try:
        url = urlsplit(value.strip())
        port = url.port
    except ValueError:
        raise ValueError("Проверьте адрес и порт публикации 1С (1–65535).") from None
    if port == 0 or url.netloc.endswith(":"):
        raise ValueError("Укажите порт публикации 1С от 1 до 65535.")
    if (
        url.hostname
        and "." in url.hostname
        and all(char in "0123456789." for char in url.hostname)
    ):
        try:
            IPv4Address(url.hostname)
        except ValueError:
            raise ValueError("Проверьте IPv4-адрес публикации 1С.") from None
    publication = url.path.strip("/").removesuffix("/odata/standard.odata")
    if (
        not url.hostname
        or any(char.isspace() or char == "\\" for char in url.netloc)
        or url.username is not None
        or "?" in value
        or "#" in value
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
    return f"{url.scheme}://{url.netloc}", publication


def load_source(table: Mapping[str, object]) -> Source:
    return Source(
        *publication_address(required(table, "url")),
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
        raise ValueError("Нельзя одновременно указывать разделы «source» и «sources».")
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


def _mapping_technical(table: Mapping[str, object]) -> dict[str, object]:
    technical: dict[str, object] = {}
    for key in MAPPING_TECHNICAL_FIELDS:
        if key in table:
            technical[key] = deepcopy(table[key])
    prices = table.get("prices")
    if isinstance(prices, Mapping):
        extracted = {
            key: deepcopy(prices[key]) for key in MAPPING_PRICE_FIELDS if key in prices
        }
        if extracted:
            technical["prices"] = extracted
    return technical


def _split_profile(
    profile: Mapping[str, object],
) -> tuple[dict[str, object], dict[str, object]]:
    """Отделить технические поля от бизнес-полей и локальных расширений."""
    if "prices" in profile and not isinstance(profile["prices"], Mapping):
        raise ValueError("Укажите раздел «prices».")
    technical = _mapping_technical(profile)
    local = {
        key: deepcopy(value)
        for key, value in profile.items()
        if key not in MAPPING_TECHNICAL_FIELDS and key not in {"mapping", "prices"}
    }
    if "prices" in profile:
        prices = profile["prices"]
        assert isinstance(prices, Mapping)
        remaining = {
            key: deepcopy(value)
            for key, value in prices.items()
            if key not in MAPPING_PRICE_FIELDS
        }
        if remaining:
            local["prices"] = remaining
    return technical, local


def bind_profile(profile: Mapping[str, object], mapping_id: str) -> dict[str, object]:
    """Собрать бизнес-профиль с явной ссылкой на сопоставление 1С."""
    if not isinstance(profile, Mapping):
        raise ValueError("Профиль должен быть объектом.")
    if not isinstance(mapping_id, str) or not mapping_id.strip():
        raise ValueError("Укажите идентификатор сопоставления 1С.")
    _, local = _split_profile(profile)
    local["mapping"] = mapping_id.strip()
    return local


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return tuple(sorted((str(key), _freeze(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _validate_mapping_technical(
    mapping_id: str, mapping: Mapping[str, object], technical: Mapping[str, object]
) -> None:
    if "prices" in mapping and not isinstance(mapping["prices"], Mapping):
        raise ValueError(f"Сопоставление «{mapping_id}»: укажите раздел «prices».")
    source_id = mapping.get("source")
    synthetic: dict[str, object] = {"source": source_id, "filter": "true"}
    for key, value in technical.items():
        synthetic[key] = deepcopy(value)
    try:
        load_profile(synthetic)
    except ValueError as error:
        raise ValueError(f"Сопоставление «{mapping_id}»: {error}") from None


def _validate_mappings(
    mappings: Mapping[str, object],
    sources: Mapping[str, object] | None = None,
) -> None:
    seen: dict[tuple[object, object], str] = {}
    for mapping_id, value in mappings.items():
        if not isinstance(mapping_id, str) or not mapping_id.strip():
            raise ValueError(
                "Сопоставление 1С: идентификатор должен быть непустой строкой."
            )
        if not isinstance(value, Mapping):
            raise ValueError(f"Укажите раздел «mappings.{mapping_id}».")
        source_id = value.get("source")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError(f"Сопоставление «{mapping_id}»: укажите источник 1С.")
        if sources is not None and source_id not in sources:
            raise ValueError(
                f"Сопоставление «{mapping_id}»: источник 1С «{source_id}» не найден."
            )
        if "title" in value and not isinstance(value["title"], str):
            raise ValueError(
                f"Сопоставление «{mapping_id}»: title должно быть строкой."
            )
        technical = _mapping_technical(value)
        _validate_mapping_technical(mapping_id, value, technical)
        token = (source_id, _freeze(technical))
        if token in seen:
            raise ValueError(
                f"Неоднозначные сопоставления «{seen[token]}» и «{mapping_id}»: "
                f"одинаковые технические поля для источника «{source_id}»."
            )
        seen[token] = mapping_id


def _find_or_create_mapping(
    profile_id: str,
    source_id: str,
    technical: Mapping[str, object],
    profile: Mapping[str, object],
    mappings: dict[str, object],
    used_ids: set[str],
) -> str:
    for mapping_id, value in mappings.items():
        if (
            isinstance(value, Mapping)
            and value.get("source") == source_id
            and _mapping_technical(value) == technical
        ):
            return mapping_id
    base = profile_id if profile_id.strip() else "mapping"
    candidate = base
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base}_{suffix}"
        suffix += 1
    title = profile.get("title")
    mapping: dict[str, object] = {
        "source": source_id,
        "title": title if isinstance(title, str) else "",
    }
    for field_name in MAPPING_TECHNICAL_FIELDS:
        if field_name in technical:
            mapping[field_name] = deepcopy(technical[field_name])
    if "prices" in technical:
        mapping["prices"] = deepcopy(technical["prices"])
    mappings[candidate] = mapping
    used_ids.add(candidate)
    return candidate


def normalize_mappings(data: Mapping[str, object]) -> dict[str, object]:
    """Нормализовать источники и вынести технические поля в mappings.

    Функция не изменяет вход и ничего не пишет на диск. Старые профили с
    встроенными техническими полями переносятся в общий раздел ``mappings``.
    Одинаковые по всем техническим полям сопоставления одного источника
    переиспользуются, разные остаются раздельными. Идентификатор нового
    сопоставления берётся из отсортированного идентификатора профиля с
    суффиксом при занятом имени. Бизнес-поля, включая отборы, выбранные
    товары и неизвестные локальные поля, остаются в профиле.
    """
    if not isinstance(data, Mapping):
        raise ValueError("Настройки должны быть объектом.")
    if "source" in data and "sources" not in data:
        legacy = data.get("source")
        if not isinstance(legacy, Mapping):
            raise ValueError("Укажите раздел «source».")
    normalized = normalize_sources(data)
    sources = normalized.get("sources")
    if not isinstance(sources, Mapping):
        raise ValueError("Укажите раздел «sources».")
    raw_profiles = normalized.get("profiles")
    if not isinstance(raw_profiles, Mapping):
        raise ValueError("Укажите раздел «profiles».")
    if "mappings" in normalized:
        raw_mappings = normalized.get("mappings")
        if not isinstance(raw_mappings, Mapping):
            raise ValueError("Укажите раздел «mappings».")
        mappings: dict[str, object] = {}
        for mapping_id, value in raw_mappings.items():
            if not isinstance(mapping_id, str) or not mapping_id.strip():
                raise ValueError(
                    "Сопоставление 1С: идентификатор должен быть непустой строкой."
                )
            if not isinstance(value, Mapping):
                raise ValueError(f"Укажите раздел «mappings.{mapping_id}».")
            mapping = deepcopy(dict(value))
            if "title" not in mapping:
                mapping["title"] = ""
            mappings[mapping_id] = mapping
    else:
        mappings = {}
    _validate_mappings(mappings, sources)

    profile_ids = list(raw_profiles)
    processed: dict[str, object] = {}
    used_ids = set(mappings)
    for profile_id in sorted(profile_ids):
        raw_profile = raw_profiles[profile_id]
        if not isinstance(raw_profile, Mapping):
            raise ValueError(f"Укажите раздел «{profile_id}».")
        profile = deepcopy(dict(raw_profile))
        source_id = profile.get("source")
        if not isinstance(source_id, str):
            raise ValueError(f"Профиль «{profile_id}»: укажите источник 1С.")
        technical, _ = _split_profile(profile)
        if "mapping" in profile:
            bound = profile.get("mapping")
            if not isinstance(bound, str) or not bound.strip():
                raise ValueError(
                    f"Профиль «{profile_id}»: укажите идентификатор сопоставления."
                )
            mapping_id = bound.strip()
            if mapping_id not in mappings:
                raise ValueError(
                    f"Профиль «{profile_id}»: сопоставление «{mapping_id}» не найдено."
                )
            mapping = mappings[mapping_id]
            if not isinstance(mapping, Mapping) or mapping.get("source") != source_id:
                raise ValueError(
                    f"Профиль «{profile_id}»: сопоставление «{mapping_id}» "
                    "относится к другому источнику 1С."
                )
            if technical:
                raise ValueError(
                    f"Профиль «{profile_id}»: смешивает бизнес-поля и "
                    "технические поля сопоставления."
                )
            profile["mapping"] = mapping_id
            processed[profile_id] = profile
        else:
            if not technical:
                raise ValueError(
                    f"Профиль «{profile_id}»: укажите сопоставление в поле «mapping»."
                )
            mapping_id = _find_or_create_mapping(
                profile_id, source_id, technical, profile, mappings, used_ids
            )
            processed[profile_id] = bind_profile(profile, mapping_id)

    normalized["mappings"] = mappings
    normalized["profiles"] = {
        profile_id: processed[profile_id] for profile_id in profile_ids
    }
    _validate_mappings(mappings, sources)
    return normalized


def resolve_profile(
    profile: Mapping[str, object], mappings: Mapping[str, object]
) -> dict[str, object]:
    """Собрать плоский технический профиль из бизнес-профиля и сопоставления.

    Результат подходит для :func:`load_profile` и старого мастера. Технические
    поля и период цен берутся из сопоставления, бизнес-отборы и локальные
    неизвестные поля остаются из профиля.
    """
    if not isinstance(profile, Mapping):
        raise ValueError("Профиль должен быть объектом.")
    if not isinstance(mappings, Mapping):
        raise ValueError("Укажите раздел «mappings».")
    _validate_mappings(mappings)
    technical, local = _split_profile(profile)
    if "mapping" not in profile:
        if not technical:
            raise ValueError(
                "Профиль: укажите сопоставление в поле «mapping» или технические поля."
            )
        return deepcopy(dict(profile))
    if technical:
        raise ValueError(
            "Профиль: смешивает бизнес-поля и технические поля сопоставления."
        )

    bound = profile.get("mapping")
    if not isinstance(bound, str) or not bound.strip():
        raise ValueError("Профиль: укажите идентификатор сопоставления.")
    mapping_id = bound.strip()
    if mapping_id not in mappings:
        raise ValueError(f"Профиль: сопоставление «{mapping_id}» не найдено.")
    mapping = mappings[mapping_id]
    if not isinstance(mapping, Mapping):
        raise ValueError(f"Укажите раздел «mappings.{mapping_id}».")
    source_id = profile.get("source")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("Профиль: укажите источник 1С.")
    mapping_source = mapping.get("source")
    if source_id != mapping_source:
        raise ValueError(
            f"Профиль: сопоставление «{mapping_id}» относится к другому источнику 1С."
        )

    result = local
    result["mapping"] = mapping_id
    technical = _mapping_technical(mapping)
    for field_name in MAPPING_TECHNICAL_FIELDS:
        if field_name in technical:
            result[field_name] = deepcopy(technical[field_name])
    prices = result.get("prices")
    resolved_prices = dict(prices) if isinstance(prices, Mapping) else {}
    mapping_prices = mapping.get("prices")
    if isinstance(mapping_prices, Mapping):
        for field in MAPPING_PRICE_FIELDS:
            if field in mapping_prices:
                resolved_prices[field] = deepcopy(mapping_prices[field])
    if resolved_prices:
        result["prices"] = resolved_prices
    else:
        result.pop("prices", None)
    return result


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


def load_profile(table: Mapping[str, object]) -> Profile:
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
    missing_price, skip_wrong_unit = load_price_policies(table, data)
    allow_zero_price = table.get("allow_zero_price", False)
    if not isinstance(allow_zero_price, bool):
        raise ValueError("Настройка «allow_zero_price» должна быть true или false.")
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
    include_subgroups = table.get("include_subgroups", False)
    if not isinstance(include_subgroups, bool):
        raise ValueError("Настройка «include_subgroups» должна быть true или false.")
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
    normalized = normalize_mappings(data)
    raw_sources = section(normalized.get("sources"), "sources")
    sources = {
        key: load_source(section(value, f"sources.{key}"))
        for key, value in raw_sources.items()
    }
    raw_mappings = section(normalized.get("mappings"), "mappings")
    profiles = {
        key: load_profile(resolve_profile(section(value, key), raw_mappings))
        for key, value in section(normalized.get("profiles"), "profiles").items()
    }
    for key, profile in profiles.items():
        if profile.source_id not in sources:
            raise ValueError(
                f"Профиль «{key}»: источник 1С «{profile.source_id}» не найден."
            )
    scales: dict[str, Scale] = {}
    disabled_errors: dict[str, str] = {}
    endpoints: set[tuple[str, int]] = set()
    raw_scales = section(normalized.get("scales", {}), "scales")
    for key, value in raw_scales.items():
        scale = section(value, key)
        enabled = scale.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"Весы «{key}»: enabled должно быть true или false.")
        try:
            device = load_scale(key, scale, profiles)
        except ValueError as error:
            if enabled:
                raise
            disabled_errors[key] = str(error)
            continue
        if not enabled:
            continue
        endpoint = (device.host, device.port)
        if endpoint in endpoints:
            raise ValueError(
                f"Весы «{key}»: этот адрес уже назначен другому устройству."
            )
        endpoints.add(endpoint)
        scales[key] = device
    scale_groups = load_scale_groups(
        section(normalized.get("scale_groups", {}), "scale_groups"), set(raw_scales)
    )
    return Settings(sources, profiles, scales, scale_groups, disabled_errors)


def load_scale(
    key: str, scale: Mapping[str, object], profiles: Mapping[str, object]
) -> Scale:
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
    upload_shelf_life = scale.get("upload_shelf_life", True)
    if not isinstance(upload_shelf_life, bool):
        raise ValueError(f"Весы «{key}»: upload_shelf_life должно быть true или false.")
    lookup_new_plu_only = scale.get("lookup_new_plu_only", False)
    if not isinstance(lookup_new_plu_only, bool):
        raise ValueError(
            f"Весы «{key}»: lookup_new_plu_only должно быть true или false."
        )
    verify_item_code = scale.get("verify_item_code", True)
    if not isinstance(verify_item_code, bool):
        raise ValueError(f"Весы «{key}»: verify_item_code должно быть true или false.")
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
