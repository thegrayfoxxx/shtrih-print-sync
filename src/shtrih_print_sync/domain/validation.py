"""Проверка значений настроек и связей между разделами."""

from collections.abc import Mapping
from ipaddress import IPv4Address
from typing import TypeGuard
from urllib.parse import urlsplit

from .settings import SHELF_LIFE_UNITS, LabelMapping, MissingPrice, ScaleGroup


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


def load_price_policies(
    table: Mapping[str, object], prices: Mapping[str, object], *, path: str = "profile"
) -> tuple[MissingPrice, bool]:
    # Профили 0.4.0: missing_kg_price управлял и пропусками, и единицей цены.
    legacy_zero = flag(table, "upload_zero_price", path=path)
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


def is_flag(value: object) -> TypeGuard[bool]:
    return type(value) is bool


def flag(
    table: Mapping[str, object], key: str, *, path: str, default: bool = False
) -> bool:
    value = table.get(key, default)
    if not is_flag(value):
        raise ValueError(f"{path}.{key} должно быть true или false.")
    return value


def profile_source(
    profile_id: str, profile: Mapping[str, object], sources: Mapping[str, object]
) -> str:
    if "source" in profile:
        bound = profile["source"]
        if not isinstance(bound, str) or not bound.strip():
            raise ValueError(
                f"Профиль «{profile_id}»: укажите идентификатор источника 1С."
            )
        source_id = bound.strip()
    elif len(sources) == 1:
        source_id = next(iter(sources))
    else:
        raise ValueError(
            f"Профиль «{profile_id}»: укажите источник 1С в поле «source»."
        )
    if source_id not in sources:
        raise ValueError(
            f"Профиль «{profile_id}»: источник 1С «{source_id}» не найден."
        )
    return source_id


def profile_mapping(
    profile: Mapping[str, object], mappings: Mapping[str, object], label: str
) -> str:
    bound = profile.get("mapping")
    if not isinstance(bound, str) or not bound.strip():
        raise ValueError(f"{label}: укажите идентификатор сопоставления.")
    mapping_id = bound.strip()
    if mapping_id not in mappings:
        raise ValueError(f"{label}: сопоставление «{mapping_id}» не найдено.")
    mapping = mappings[mapping_id]
    if not isinstance(mapping, Mapping):
        raise ValueError(f"Укажите раздел «mappings.{mapping_id}».")
    source_id = profile.get("source")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError(f"{label}: укажите источник 1С.")
    mapping_source = mapping.get("source")
    if source_id != mapping_source:
        raise ValueError(
            f"{label}: сопоставление «{mapping_id}» относится к другому источнику 1С."
        )
    return mapping_id
