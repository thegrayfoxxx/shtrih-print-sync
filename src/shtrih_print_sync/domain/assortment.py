"""Выбор групп и отметки товаров независимо от текущего поиска."""

from collections.abc import Sequence, Set
from uuid import UUID


def product_key(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return str(UUID(text))
    except ValueError:
        return text


def product_keys(value: object) -> set[str]:
    if not isinstance(value, (list, tuple)):
        return set()
    keys = {product_key(item) for item in value}
    return {key for key in keys if key is not None}


def group_selection(
    *,
    limited: bool,
    available: bool,
    selected: Set[str],
    choices: Sequence[tuple[str, str]] | None,
    nested: bool,
) -> tuple[tuple[str, ...], bool]:
    if not limited:
        return (), False
    if not available:
        raise ValueError("Публикация 1С не содержит иерархию этого справочника.")
    if not selected:
        raise ValueError("Выберите группы товаров или отключите отбор по группам.")
    if choices is not None and selected - {key for key, _title in choices}:
        raise ValueError("Снимите отметки с групп, которых больше нет в справочнике.")
    return tuple(sorted(selected)), nested


def product_choices(products: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    unique: dict[str, str] = {}
    for key, name in products:
        if normalized := product_key(key):
            unique.setdefault(normalized, name.strip())
    return list(unique.items())


def filtered_products(
    products: Sequence[tuple[str, str]], marked: Set[str], query: str, only_marked: bool
) -> tuple[list[tuple[str, str]], list[str]]:
    query = query.strip().casefold()
    shown = [
        (key, name)
        for key, name in products
        if (not only_marked or key in marked)
        and (query in name.casefold() or query in key.casefold())
    ]
    return shown, sorted(marked - {key for key, _ in products})


def assortment_fields(
    mode: str,
    marked: Set[str],
    groups: tuple[tuple[str, ...], bool],
    require_selection: bool,
) -> dict[str, object]:
    result: dict[str, object] = {}
    keys, nested = groups
    if keys:
        result["product_groups"] = list(keys)
        if nested:
            result["include_subgroups"] = True
    if mode in ("specific", "exclude"):
        if require_selection and not marked:
            suffix = " для исключения" if mode == "exclude" else ""
            raise ValueError(
                f"Отметьте хотя бы один товар{suffix} или выберите весь ассортимент по отбору."
            )
        if marked:
            result[
                "selected_products" if mode == "specific" else "excluded_products"
            ] = sorted(marked)
    return result
