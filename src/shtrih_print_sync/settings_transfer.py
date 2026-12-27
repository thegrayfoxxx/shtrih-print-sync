"""Перенос настроек между кассами без паролей и служебных данных.

Файл экспорта — обычный JSON с полем ``version``. Базовый формат (версия 5)
хранит источники 1С в разделе ``sources``, технические соответствия полей 1С в
разделе ``mappings`` и бизнес-ассортименты в ``profiles``. Каждый профиль явно
ссылается на источник (``profile.source``) и соответствие
(``profile.mapping``), причём источник профиля совпадает с источником
соответствия. Версия 4 добавила правила отбора и цен, версия 5 — политику
отсутствующего SKU и поля описания и срока годности в сопоставлениях.
Версия 6 добавляет необязательное поле профиля ``multiple_sku`` и выводится
только для профилей с этим полем; без него экспорт остаётся версии 5.
При импорте принимаются также форматы версий 1–5: одиночный ``source``
версии 1 становится источником ``default``, а старые профили с техническими
полями переносятся в ``mappings`` штатной миграцией конфигурации.

В файле нет значений учётных данных и ссылок на Credential Manager: поля
``username_env`` и ``password_env`` в него не записываются.
:func:`read_settings_export` перед проверкой подставляет фиксированные заглушки
из этого модуля и возвращает их в словаре в каноническом формате.
Одинаковая заглушка для нескольких источников допустима только как временная
ссылка для :func:`config.parse_settings`: интерфейс настроек должен заменить
каждую заглушку каждого источника на новую уникальную ссылку и запросить
соответствующий секрет, а также собрать пароли всех весов, прежде чем атомарно
сохранять настройки.

Экспортируются только поля, которые понимает :func:`config.parse_settings`.
Неизвестные поля не попадают ни в файл, ни в результат импорта.
"""

import json
import math
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from .config import (  # noqa: F401 - DEFAULT_SOURCE_ID реэкспортируется
    DEFAULT_SOURCE_ID,
    normalize_mappings,
    normalize_sources,
    parse_settings,
    write_json,
)

EXPORT_VERSION = 5
MAPPING_EXPORT_VERSION = 3
PROFILE_V4_EXPORT_VERSION = 4
MAPPING_V5_EXPORT_VERSION = 5
PROFILE_V6_EXPORT_VERSION = 6
PREVIOUS_EXPORT_VERSION = 2
LEGACY_EXPORT_VERSION = 1

# Фиксированные ссылки-заглушки. Они допустимы для parse_settings и никогда
# не совпадают с реальными ссылками Credential Manager. Для нескольких
# источников одна и та же заглушка используется только при проверке импорта:
# интерфейс должен заменить её отдельной уникальной ссылкой для каждого
# источника и каждого веса при применении импорта.
SOURCE_USERNAME_REF = "settings_export_username"
SOURCE_PASSWORD_REF = "settings_export_password"
SCALE_PASSWORD_REF = "settings_export_scale_password"


def _string(value: object) -> bool:
    return isinstance(value, str)


def _string_or_false(value: object) -> bool:
    return isinstance(value, str) or value is False


def _boolean(value: object) -> bool:
    return type(value) is bool


def _integer(value: object) -> bool:
    return type(value) is int


def _integer_or_decimal_string(value: object) -> bool:
    return type(value) is int or (
        isinstance(value, str) and value.isascii() and value.isdecimal()
    )


def _number(value: object) -> bool:
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            return math.isfinite(float(value))
        except ValueError:
            return False
    return False


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


FieldCheck = tuple[Callable[[object], bool], str]
Schema = dict[str, FieldCheck]

SOURCE_SCHEMA: Schema = {
    "title": (_string, "строкой"),
    "url": (_string, "строкой"),
    "timezone": (_string, "строкой"),
}
MAPPING_V5_FIELDS: Schema = {
    "description_field": (_string_or_false, "строкой или false"),
    "shelf_life_field": (_string_or_false, "строкой или false"),
    "shelf_life_unit_field": (_string, "строкой"),
    "shelf_life_unit": (_string, "строкой"),
}
MAPPING_SCHEMA: Schema = {
    "source": (_string, "строкой"),
    "title": (_string, "строкой"),
    "entity": (_string, "строкой"),
    "plu": (_string, "строкой"),
    "code": (_string, "строкой"),
    "name": (_string, "строкой"),
    "price": (_string, "строкой"),
    "product_key": (_string, "строкой"),
    "code_source": (_string, "строкой"),
    "exchange_rule": (_string, "строкой"),
    **MAPPING_V5_FIELDS,
}
MAPPING_PRICES_SCHEMA: Schema = {
    "entity": (_string, "строкой"),
    "product_key": (_string, "строкой"),
    "value": (_string, "строкой"),
    "period": (_string, "строкой"),
}
PROFILE_V4_FIELDS: Schema = {
    "excluded_products": (_string_list, "списком строк"),
    "allow_zero_price": (_boolean, "true или false"),
    "product_groups": (_string_list, "списком строк"),
    "include_subgroups": (_boolean, "true или false"),
}
PROFILE_V5_FIELDS: Schema = {
    "missing_sku": (_string, "строкой"),
}
PROFILE_V6_FIELDS: Schema = {
    "multiple_sku": (_string, "строкой"),
}
PROFILE_SCHEMA: Schema = {
    "source": (_string, "строкой"),
    "mapping": (_string, "строкой"),
    "filter": (_string, "строкой"),
    "title": (_string, "строкой"),
    "long_names": (_string, "строкой"),
    "selected_products": (_string_list, "списком строк"),
    "upload_zero_price": (_boolean, "true или false"),
    "missing_price": (_string, "строкой"),
    "price_kind_title": (_string, "строкой"),
    **PROFILE_V4_FIELDS,
    **PROFILE_V5_FIELDS,
    **PROFILE_V6_FIELDS,
}
PROFILE_PRICES_SCHEMA: Schema = {
    "filter": (_string, "строкой"),
    "missing_kg_price": (_string, "строкой"),
    "wrong_unit_price": (_string, "строкой"),
}
SCALE_SCHEMA: Schema = {
    "name": (_string, "строкой"),
    "host": (_string, "строкой"),
    "port": (_integer_or_decimal_string, "целым числом или десятичной строкой"),
    "local_port": (_integer_or_decimal_string, "целым числом или десятичной строкой"),
    "timeout": (_number, "числом"),
    "transport": (_string, "строкой"),
    "profile": (_string, "строкой"),
    "enabled": (_boolean, "true или false"),
    "batch_upload": (_boolean, "true или false"),
    "fast_load": (_boolean, "true или false"),
    "upload_descriptions": (_boolean, "true или false"),
    "upload_shelf_life": (_boolean, "true или false"),
    "lookup_new_plu_only": (_boolean, "true или false"),
    "verify_item_code": (_boolean, "true или false"),
    "verify_plu": (_boolean, "true или false"),
    "verify_messages": (_boolean, "true или false"),
    "udp_read_retries": (_integer, "целым числом"),
}
SCALE_GROUP_SCHEMA: Schema = {
    "name": (_string, "строкой"),
    "members": (_string_list, "списком строк"),
}

MAPPING_TECHNICAL_PROFILE_FIELDS = frozenset(
    {
        "entity",
        "plu",
        "code",
        "name",
        "price",
        "product_key",
        "code_source",
        "exchange_rule",
        *MAPPING_V5_FIELDS,
    }
)
MAPPING_TECHNICAL_PRICE_FIELDS = frozenset({"entity", "product_key", "value", "period"})
PROFILE_BUSINESS_PRICE_FIELDS = frozenset(
    {"filter", "missing_kg_price", "wrong_unit_price"}
)


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"Файл настроек: раздел «{label}» должен быть объектом.")
    return value


def _allowed(
    table: Mapping[str, object], schema: Mapping[str, FieldCheck], label: str
) -> dict[str, object]:
    """Копия только известных полей с явной проверкой их формы."""
    result: dict[str, object] = {}
    for key, (check, expected) in schema.items():
        if key not in table:
            continue
        value = table[key]
        if not check(value):
            raise ValueError(f"Поле «{label}.{key}»: ожидается {expected}.")
        result[key] = value
    return result


def _safe_url(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "Укажите HTTPS-адрес публикации 1С без логина, пароля и параметров."
        )
    url = value.strip()
    if any(character in url for character in "\r\n\t"):
        raise ValueError("Адрес публикации 1С содержит недопустимые символы.")
    parsed = urlsplit(url)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Укажите HTTPS-адрес публикации 1С без логина, пароля и параметров."
        )
    return url


def _sanitized_source(value: object, key: str) -> dict[str, object]:
    source = _mapping(value, f"sources.{key}")
    result = _allowed(source, SOURCE_SCHEMA, f"sources.{key}")
    if "url" in result:
        result["url"] = _safe_url(result["url"])
    return result


def _sanitized_mapping(
    value: object, key: str, version: int | None
) -> dict[str, object]:
    mapping = _mapping(value, f"mappings.{key}")
    if (
        version is not None
        and version < MAPPING_V5_EXPORT_VERSION
        and MAPPING_V5_FIELDS.keys() & mapping.keys()
    ):
        raise ValueError(
            f"Файл настроек: поля соответствия «{key}» требуют формата "
            f"экспорта версии {MAPPING_V5_EXPORT_VERSION}."
        )
    result = _allowed(mapping, MAPPING_SCHEMA, f"mappings.{key}")
    if "prices" in mapping:
        prices = _mapping(mapping["prices"], f"mappings.{key}.prices")
        result["prices"] = _allowed(
            prices, MAPPING_PRICES_SCHEMA, f"mappings.{key}.prices"
        )
    return result


def _sanitized_profile(
    value: object, key: str, version: int | None
) -> dict[str, object]:
    profile = _mapping(value, key)
    if (
        version is not None
        and version < PROFILE_V4_EXPORT_VERSION
        and PROFILE_V4_FIELDS.keys() & profile.keys()
    ):
        raise ValueError(
            f"Настройки ассортимента «{key}» требуют формата экспорта версии "
            f"{PROFILE_V4_EXPORT_VERSION}."
        )
    if (
        version is not None
        and version < MAPPING_V5_EXPORT_VERSION
        and PROFILE_V5_FIELDS.keys() & profile.keys()
    ):
        raise ValueError(
            f"Настройки ассортимента «{key}» требуют формата экспорта версии "
            f"{MAPPING_V5_EXPORT_VERSION}."
        )
    if (
        version is not None
        and version < PROFILE_V6_EXPORT_VERSION
        and PROFILE_V6_FIELDS.keys() & profile.keys()
    ):
        raise ValueError(
            f"Настройки ассортимента «{key}» требуют формата экспорта версии "
            f"{PROFILE_V6_EXPORT_VERSION}."
        )
    result = _allowed(profile, PROFILE_SCHEMA, f"profiles.{key}")
    if "prices" in profile:
        prices = _mapping(profile["prices"], f"profiles.{key}.prices")
        result["prices"] = _allowed(
            prices, PROFILE_PRICES_SCHEMA, f"profiles.{key}.prices"
        )
    return result


def _sanitized_scale(value: object, key: str, version: int | None) -> dict[str, object]:
    scale = _mapping(value, key)
    if (
        version is not None
        and version < MAPPING_V5_EXPORT_VERSION
        and "upload_shelf_life" in scale
    ):
        raise ValueError(
            f"Настройки срока годности весов «{key}» требуют формата версии 5."
        )
    return _allowed(scale, SCALE_SCHEMA, f"scales.{key}")


def _sanitized_group(value: object, key: str) -> dict[str, object]:
    group = _mapping(value, key)
    return _allowed(group, SCALE_GROUP_SCHEMA, f"scale_groups.{key}")


def _non_blank(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Файл настроек: {label}.")
    return value.strip()


def _require_explicit_profile_sources(data: Mapping[str, object]) -> None:
    """Запретить неявную привязку профиля к единственному источнику в v2."""
    profiles = data.get("profiles", {})
    if not isinstance(profiles, Mapping):
        return
    for key, value in profiles.items():
        if isinstance(value, Mapping) and "source" not in value:
            raise ValueError(f"Файл настроек: для профиля «{key}» не указан источник.")


def _validate_canonical_shape(data: Mapping[str, object]) -> None:
    """Проверить ссылки и запретить смешение технических полей в v3."""
    if "sources" not in data:
        raise ValueError("Файл настроек: отсутствует раздел «sources».")
    if "mappings" not in data:
        raise ValueError("Файл настроек: отсутствует раздел «mappings».")
    raw_sources = data.get("sources")
    mappings = data.get("mappings")
    profiles = data.get("profiles", {})
    if not isinstance(raw_sources, Mapping):
        raise ValueError("Файл настроек: раздел «sources» должен быть объектом.")
    if not isinstance(mappings, Mapping):
        raise ValueError("Файл настроек: раздел «mappings» должен быть объектом.")
    if not isinstance(profiles, Mapping):
        raise ValueError("Файл настроек: раздел «profiles» должен быть объектом.")

    mapping_sources: dict[str, str] = {}
    for key, value in mappings.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(
                "Файл настроек: идентификатор соответствия должен быть непустой строкой."
            )
        if not isinstance(value, Mapping):
            raise ValueError(
                f"Файл настроек: раздел «mappings.{key}» должен быть объектом."
            )
        if "source" not in value:
            raise ValueError(
                f"Файл настроек: для соответствия «{key}» не указан источник."
            )
        source = _non_blank(
            value.get("source"), f"в соответствии «{key}» указан неверный источник"
        )
        if source not in raw_sources:
            raise ValueError(
                f"Файл настроек: соответствие «{key}» ссылается на неизвестный "
                f"источник «{source}»."
            )
        prices = value.get("prices")
        if isinstance(prices, Mapping) and any(
            field in prices for field in PROFILE_BUSINESS_PRICE_FIELDS
        ):
            raise ValueError(
                f"Файл настроек: в технических ценах соответствия «{key}» "
                "найдены поля ассортимента."
            )
        mapping_sources[key] = source

    for key, value in profiles.items():
        if not isinstance(value, Mapping):
            raise ValueError(f"Файл настроек: раздел «{key}» должен быть объектом.")
        if "source" not in value:
            raise ValueError(f"Файл настроек: для профиля «{key}» не указан источник.")
        if "mapping" not in value:
            raise ValueError(
                f"Файл настроек: для профиля «{key}» не указано соответствие."
            )
        source = _non_blank(
            value.get("source"), f"в профиле «{key}» указан неверный источник"
        )
        mapping_id = _non_blank(
            value.get("mapping"), f"в профиле «{key}» указано неверное соответствие"
        )
        if any(field in value for field in MAPPING_TECHNICAL_PROFILE_FIELDS):
            raise ValueError(
                f"Файл настроек: профиль «{key}» смешивает бизнес-поля и "
                "технические поля соответствия."
            )
        prices = value.get("prices")
        if isinstance(prices, Mapping) and any(
            field in prices for field in MAPPING_TECHNICAL_PRICE_FIELDS
        ):
            raise ValueError(
                f"Файл настроек: в ценах профиля «{key}» найдены технические "
                "поля соответствия."
            )
        if source not in raw_sources:
            raise ValueError(
                f"Файл настроек: профиль «{key}» ссылается на неизвестный "
                f"источник «{source}»."
            )
        if mapping_id not in mapping_sources:
            raise ValueError(
                f"Файл настроек: профиль «{key}» ссылается на неизвестное "
                f"соответствие «{mapping_id}»."
            )
        if mapping_sources[mapping_id] != source:
            raise ValueError(
                f"Файл настроек: профиль «{key}» относится к источнику "
                f"«{source}», а соответствие «{mapping_id}» — к источнику "
                f"«{mapping_sources[mapping_id]}»."
            )


def _without_legacy_mapping_fields(
    data: Mapping[str, object],
) -> dict[str, object]:
    """Не дать старым v1/v2 подсунуть новые ссылки на соответствия."""
    legacy = dict(data)
    legacy.pop("mappings", None)
    profiles = legacy.get("profiles")
    if isinstance(profiles, Mapping):
        cleaned: dict[str, object] = {}
        for key, value in profiles.items():
            if isinstance(value, Mapping):
                profile = dict(value)
                profile.pop("mapping", None)
                cleaned[key] = profile
            else:
                cleaned[key] = value
        legacy["profiles"] = cleaned
    return legacy


def _normalize(data: Mapping[str, object], version: int | None) -> dict[str, object]:
    """Проверить форму версии, мигрировать старые данные и вернуть канонический корень."""
    if version == LEGACY_EXPORT_VERSION:
        if "source" not in data:
            raise ValueError("Файл настроек: отсутствует раздел «source».")
        legacy = _without_legacy_mapping_fields(data)
        return normalize_mappings(normalize_sources(legacy))
    if version == PREVIOUS_EXPORT_VERSION:
        if "sources" not in data:
            raise ValueError("Файл настроек: отсутствует раздел «sources».")
        _require_explicit_profile_sources(data)
        legacy = _without_legacy_mapping_fields(data)
        return normalize_mappings(normalize_sources(legacy))
    if version in {
        MAPPING_EXPORT_VERSION,
        PROFILE_V4_EXPORT_VERSION,
        EXPORT_VERSION,
        PROFILE_V6_EXPORT_VERSION,
    }:
        _validate_canonical_shape(data)
        return normalize_mappings(normalize_sources(data))
    # Экспорт текущего формата проверяет ссылки явно, чтобы не дать
    # normalize_mappings молча мигрировать смешанные или висячие ссылки.
    if "mappings" in data:
        _validate_canonical_shape(data)
        return normalize_mappings(normalize_sources(data))
    # Экспорт по-прежнему принимает старые входные настройки.
    if "sources" in data:
        _require_explicit_profile_sources(data)
    return normalize_mappings(normalize_sources(data))


def _sanitized_settings(
    data: Mapping[str, object], version: int | None = None
) -> dict[str, object]:
    normalized = _normalize(data, version)
    raw_sources = _mapping(normalized.get("sources"), "sources")
    sources = {key: _sanitized_source(value, key) for key, value in raw_sources.items()}
    if not sources:
        raise ValueError("Файл настроек: раздел «sources» не должен быть пустым.")

    raw_mappings = _mapping(normalized.get("mappings"), "mappings")
    mappings = {
        key: _sanitized_mapping(value, key, version)
        for key, value in raw_mappings.items()
    }

    raw_profiles = _mapping(normalized.get("profiles"), "profiles")
    profiles = {
        key: _sanitized_profile(value, key, version)
        for key, value in raw_profiles.items()
    }

    scales = _mapping(normalized.get("scales", {}), "scales")
    groups = _mapping(normalized.get("scale_groups", {}), "scale_groups")
    return {
        "sources": sources,
        "mappings": mappings,
        "profiles": profiles,
        "scales": {
            key: _sanitized_scale(value, key, version) for key, value in scales.items()
        },
        "scale_groups": {
            key: _sanitized_group(value, key) for key, value in groups.items()
        },
    }


def _with_placeholder_refs(settings: Mapping[str, object]) -> dict[str, object]:
    """Копия настроек с заглушками, пригодная для parse_settings."""
    sources = {
        key: {
            **_mapping(value, f"sources.{key}"),
            "username_env": SOURCE_USERNAME_REF,
            "password_env": SOURCE_PASSWORD_REF,
        }
        for key, value in _mapping(settings.get("sources"), "sources").items()
    }
    scales = {
        key: {
            **_mapping(value, key),
            "password_env": SCALE_PASSWORD_REF,
        }
        for key, value in _mapping(settings.get("scales", {}), "scales").items()
    }
    return {**settings, "sources": sources, "scales": scales}


def export_settings(data: Mapping[str, object], path: Path) -> None:
    """Проверить настройки и атомарно записать экспорт без секретов."""
    if not isinstance(data, Mapping):
        raise ValueError("Настройки должны быть объектом.")
    # Сначала проверяем каноническую форму и ссылки: normalize-функции
    # не должны молча принимать смешанные поля или чинить висячие ссылки.
    settings = _sanitized_settings(data)
    # Секреты не читаются: parse_settings проверяет только ссылки на них.
    parse_settings(data)
    # Экспорт не содержит ссылок на секреты, поэтому отдельно проверяем его
    # с синтетическими ссылками.
    parse_settings(_with_placeholder_refs(settings))
    profiles = _mapping(settings.get("profiles"), "profiles")
    version = (
        PROFILE_V6_EXPORT_VERSION
        if any(
            isinstance(profile, Mapping) and "multiple_sku" in profile
            for profile in profiles.values()
        )
        else EXPORT_VERSION
    )
    write_json(path, {"version": version, **settings})


def read_settings_export(path: Path) -> dict[str, object]:
    """Прочитать, проверить и вернуть настройки в каноническом формате.

    Результат не содержит версии и служебных полей. Это готовый словарь для
    интерфейса настроек: в нём есть ``sources`` с заглушками
    ``SOURCE_USERNAME_REF`` и ``SOURCE_PASSWORD_REF`` у каждого источника,
    ``mappings`` с техническими соответствиями и ``profiles`` с явными
    ссылками ``source`` и ``mapping``, а также ``scales`` с
    ``SCALE_PASSWORD_REF``. Перед атомарным сохранением замените каждую
    заглушку каждого источника и весов на реальную уникальную ссылку и
    запросите соответствующие секреты. Файлы версий 1–6 поддерживаются.
    Локальные настройки функция не изменяет.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError as error:
        raise ValueError("Файл настроек: неверная кодировка.") from error
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError("Файл настроек: неверный JSON.") from error
    except RecursionError as error:
        raise ValueError("Файл настроек: слишком глубокая вложенность.") from error
    if not isinstance(raw, dict):
        raise ValueError("Файл настроек: ожидается JSON-объект.")
    version = raw.get("version")
    if type(version) is not int or version not in {
        LEGACY_EXPORT_VERSION,
        PREVIOUS_EXPORT_VERSION,
        MAPPING_EXPORT_VERSION,
        PROFILE_V4_EXPORT_VERSION,
        EXPORT_VERSION,
        PROFILE_V6_EXPORT_VERSION,
    }:
        raise ValueError("Файл настроек: неподдерживаемая версия экспорта.")
    settings = _with_placeholder_refs(_sanitized_settings(raw, version))
    parse_settings(settings)
    return settings
