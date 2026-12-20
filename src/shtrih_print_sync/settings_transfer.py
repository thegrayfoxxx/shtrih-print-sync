"""Перенос настроек между кассами без паролей и служебных данных.

Файл экспорта — обычный JSON с полем ``version``. Текущий формат (версия 2)
хранит несколько источников 1С в разделе ``sources`` и явно связывает каждый
профиль с источником полем ``profile.source``. При импорте по-прежнему
принимается формат версии 1 с одним разделом ``source``: он преобразуется в
источник с идентификатором ``default``.

В файле нет значений учётных данных и ссылок на Credential Manager: поля
``username_env`` и ``password_env`` в него не записываются.
:func:`read_settings_export` перед проверкой подставляет фиксированные заглушки
из этого модуля и возвращает их в словаре в каноническом формате версии 2.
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
    normalize_sources,
    parse_settings,
    write_json,
)

EXPORT_VERSION = 2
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
PROFILE_SCHEMA: Schema = {
    "source": (_string, "строкой"),
    "entity": (_string, "строкой"),
    "filter": (_string, "строкой"),
    "plu": (_string, "строкой"),
    "code": (_string, "строкой"),
    "name": (_string, "строкой"),
    "long_names": (_string, "строкой"),
    "price": (_string, "строкой"),
    "upload_zero_price": (_boolean, "true или false"),
    "missing_price": (_string, "строкой"),
    "product_key": (_string, "строкой"),
    "code_source": (_string, "строкой"),
    "exchange_rule": (_string, "строкой"),
    "selected_products": (_string_list, "списком строк"),
    "title": (_string, "строкой"),
}
PROFILE_PRICES_SCHEMA: Schema = {
    "entity": (_string, "строкой"),
    "product_key": (_string, "строкой"),
    "value": (_string, "строкой"),
    "filter": (_string, "строкой"),
    "period": (_string, "строкой"),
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


def _sanitized_profile(value: object, key: str) -> dict[str, object]:
    profile = _mapping(value, key)
    result = _allowed(profile, PROFILE_SCHEMA, f"profiles.{key}")
    if "prices" in profile:
        prices = _mapping(profile["prices"], f"{key}.prices")
        result["prices"] = _allowed(
            prices, PROFILE_PRICES_SCHEMA, f"profiles.{key}.prices"
        )
    return result


def _sanitized_scale(value: object, key: str) -> dict[str, object]:
    return _allowed(_mapping(value, key), SCALE_SCHEMA, f"scales.{key}")


def _sanitized_group(value: object, key: str) -> dict[str, object]:
    group = _mapping(value, key)
    return _allowed(group, SCALE_GROUP_SCHEMA, f"scale_groups.{key}")


def _require_explicit_profile_sources(data: Mapping[str, object]) -> None:
    """Запретить неявную привязку профиля к единственному источнику в v2."""
    profiles = data.get("profiles", {})
    if not isinstance(profiles, Mapping):
        return
    for key, value in profiles.items():
        if isinstance(value, Mapping) and "source" not in value:
            raise ValueError(f"Файл настроек: для профиля «{key}» не указан источник.")


def _normalize(data: Mapping[str, object], version: int | None) -> dict[str, object]:
    """Проверить форму версии и вернуть канонические настройки с явными связями."""
    if version == LEGACY_EXPORT_VERSION:
        if "source" not in data:
            raise ValueError("Файл настроек: отсутствует раздел «source».")
    elif version == EXPORT_VERSION:
        if "sources" not in data:
            raise ValueError("Файл настроек: отсутствует раздел «sources».")
        _require_explicit_profile_sources(data)
    elif "sources" in data:
        # Экспорт нового формата тоже требует явной связи профиля с источником,
        # даже если источник один.
        _require_explicit_profile_sources(data)
    return normalize_sources(data)


def _sanitized_settings(
    data: Mapping[str, object], version: int | None = None
) -> dict[str, object]:
    normalized = _normalize(data, version)
    raw_sources = _mapping(normalized.get("sources"), "sources")
    sources = {key: _sanitized_source(value, key) for key, value in raw_sources.items()}

    raw_profiles = _mapping(normalized.get("profiles"), "profiles")
    profiles = {
        key: _sanitized_profile(value, key) for key, value in raw_profiles.items()
    }

    scales = _mapping(normalized.get("scales", {}), "scales")
    groups = _mapping(normalized.get("scale_groups", {}), "scale_groups")
    return {
        "sources": sources,
        "profiles": profiles,
        "scales": {key: _sanitized_scale(value, key) for key, value in scales.items()},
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
    """Проверить настройки и атомарно записать экспорт версии 2 без секретов."""
    if not isinstance(data, Mapping):
        raise ValueError("Настройки должны быть объектом.")
    # Сначала проверяем канонический v2 контракт: normalize_sources сам
    # подставил бы единственный источник профилю без поля source.
    settings = _sanitized_settings(data)
    # Секреты не читаются: parse_settings проверяет только ссылки на них.
    parse_settings(data)
    # Экспорт не содержит ссылок на секреты, поэтому отдельно проверяем его
    # с синтетическими ссылками.
    parse_settings(_with_placeholder_refs(settings))
    write_json(path, {"version": EXPORT_VERSION, **settings})


def read_settings_export(path: Path) -> dict[str, object]:
    """Прочитать, проверить и вернуть настройки в каноническом формате версии 2.

    Результат не содержит версии и служебных полей. Это готовый словарь для
    интерфейса настроек: в нём есть ``sources`` с заглушками
    ``SOURCE_USERNAME_REF`` и ``SOURCE_PASSWORD_REF`` у каждого источника, а
    также ``scales`` с ``SCALE_PASSWORD_REF``. Перед атомарным сохранением
    замените каждую заглушку каждого источника и весов на реальную уникальную
    ссылку и запросите соответствующие секреты. Файлы версии 1 с одним
    разделом ``source`` преобразуются в источник ``default``. Локальные
    настройки функция не изменяет.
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
        EXPORT_VERSION,
    }:
        raise ValueError("Файл настроек: неподдерживаемая версия экспорта.")
    settings = _with_placeholder_refs(_sanitized_settings(raw, version))
    parse_settings(settings)
    return settings
