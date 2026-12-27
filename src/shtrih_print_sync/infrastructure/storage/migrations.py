"""Нормализация локальных документов и разрешение сопоставлений."""

from collections.abc import Mapping
from copy import deepcopy

from ...application.drafts import materialize_drafts
from ...domain.settings import (
    DEFAULT_SOURCE_ID,
    MAPPING_PRICE_FIELDS,
    MAPPING_TECHNICAL_FIELDS,
)
from ...domain.validation import profile_mapping, profile_source
from .decoding import load_profile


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
    normalized = materialize_drafts(data)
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
        source_id = profile_source(profile_id, profile, raw_sources)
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
) -> str:
    for mapping_id, value in mappings.items():
        if (
            isinstance(value, Mapping)
            and value.get("source") == source_id
            and _mapping_technical(value) == technical
        ):
            return mapping_id
    base = profile_id.strip() or "mapping"
    candidate = base
    suffix = 2
    while candidate in mappings:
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
    _validate_mapping_technical(candidate, mapping, technical)
    mappings[candidate] = mapping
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
    for profile_id in sorted(profile_ids):
        raw_profile = raw_profiles[profile_id]
        if not isinstance(raw_profile, Mapping):
            raise ValueError(f"Укажите раздел «{profile_id}».")
        profile = deepcopy(dict(raw_profile))
        source_id = profile.get("source")
        if not isinstance(source_id, str):
            raise ValueError(f"Профиль «{profile_id}»: укажите источник 1С.")
        technical, local = _split_profile(profile)
        if "mapping" in profile:
            mapping_id = profile_mapping(profile, mappings, f"Профиль «{profile_id}»")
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
                profile_id, source_id, technical, profile, mappings
            )
            local["mapping"] = mapping_id
            processed[profile_id] = local

    normalized["mappings"] = mappings
    normalized["profiles"] = {
        profile_id: processed[profile_id] for profile_id in profile_ids
    }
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
    return resolve_validated_profile(profile, mappings)


def resolve_validated_profile(
    profile: Mapping[str, object], mappings: Mapping[str, object]
) -> dict[str, object]:
    """Для уже проверенного раздела mappings всего документа."""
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

    mapping_id = profile_mapping(profile, mappings, "Профиль")
    mapping = mappings[mapping_id]
    assert isinstance(mapping, Mapping)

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
