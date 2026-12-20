"""Перенос настроек между кассами без паролей и служебных данных.

Файл экспорта — обычный JSON с полем ``version``. В нём нет значений
учётных данных и ссылок на Credential Manager: поля ``username_env`` и
``password_env`` в файл не записываются. :func:`read_settings_export` перед
проверкой подставляет фиксированные заглушки из этого модуля и возвращает их
в словаре. Интерфейс настроек должен заменить каждую заглушку на новую
уникальную ссылку и запросить соответствующий секрет, прежде чем сохранять
настройки.

Экспортируются только поля, которые понимает :func:`config.parse_settings`.
Неизвестные поля не попадают ни в файл, ни в результат импорта.
"""

import json
import math
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from .config import parse_settings, write_json

EXPORT_VERSION = 1

# Фиксированные ссылки-заглушки. Они допустимы для parse_settings и никогда
# не совпадают с реальными ссылками Credential Manager. Интерфейс должен
# заменить их при применении импорта.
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
    "url": (_string, "строкой"),
    "timezone": (_string, "строкой"),
}
PROFILE_SCHEMA: Schema = {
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


def _sanitized_source(value: object) -> dict[str, object]:
    source = _mapping(value, "source")
    result = _allowed(source, SOURCE_SCHEMA, "source")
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


def _sanitized_settings(data: Mapping[str, object]) -> dict[str, object]:
    profiles = _mapping(data.get("profiles"), "profiles")
    scales = _mapping(data.get("scales", {}), "scales")
    groups = _mapping(data.get("scale_groups", {}), "scale_groups")
    return {
        "source": _sanitized_source(data.get("source")),
        "profiles": {
            key: _sanitized_profile(value, key) for key, value in profiles.items()
        },
        "scales": {key: _sanitized_scale(value, key) for key, value in scales.items()},
        "scale_groups": {
            key: _sanitized_group(value, key) for key, value in groups.items()
        },
    }


def _with_placeholder_refs(settings: Mapping[str, object]) -> dict[str, object]:
    """Копия настроек с заглушками, пригодная для parse_settings."""
    source = dict(_mapping(settings.get("source"), "source"))
    source["username_env"] = SOURCE_USERNAME_REF
    source["password_env"] = SOURCE_PASSWORD_REF
    scales = {
        key: {
            **_mapping(value, key),
            "password_env": SCALE_PASSWORD_REF,
        }
        for key, value in _mapping(settings.get("scales", {}), "scales").items()
    }
    return {**settings, "source": source, "scales": scales}


def export_settings(data: Mapping[str, object], path: Path) -> None:
    """Проверить настройки и атомарно записать экспорт без секретов."""
    if not isinstance(data, Mapping):
        raise ValueError("Настройки должны быть объектом.")
    # Секреты не читаются: parse_settings проверяет только ссылки на них.
    parse_settings(data)
    settings = _sanitized_settings(data)
    # Экспорт не содержит ссылок на секреты, поэтому отдельно проверяем его
    # с синтетическими ссылками.
    parse_settings(_with_placeholder_refs(settings))
    write_json(path, {"version": EXPORT_VERSION, **settings})


def read_settings_export(path: Path) -> dict[str, object]:
    """Прочитать, проверить и вернуть настройки с ссылками-заглушками.

    Результат не содержит версии и служебных полей. Это готовый словарь для
    интерфейса настроек: перед сохранением замените ``SOURCE_USERNAME_REF``,
    ``SOURCE_PASSWORD_REF`` и ``SCALE_PASSWORD_REF`` на реальные уникальные
    ссылки и запросите секреты. Локальные настройки функция не изменяет.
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
    if type(version) is not int or version != EXPORT_VERSION:
        raise ValueError("Файл настроек: неподдерживаемая версия экспорта.")
    settings = _with_placeholder_refs(_sanitized_settings(raw))
    parse_settings(settings)
    return settings
