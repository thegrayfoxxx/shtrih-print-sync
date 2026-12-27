from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from .catalog import CatalogIssue
from .settings import Profile
from .values import EMPTY_GUID, Row, product_key


@dataclass(frozen=True)
class ProductGroup:
    key: str
    title: str
    parent: str


def check_selected_products(
    rows: list[Row], selected: tuple[str, ...]
) -> list[CatalogIssue]:
    selection = set(selected)
    found = {str(UUID(product_key(row["Ref_Key"]))) for row in rows}
    if found - selection:
        raise ValueError("1С вернула товары вне сохранённого выбора.")
    return [
        CatalogIssue(
            "selected_product_missing",
            "Отбор товаров",
            "Не найдены выбранные товары: позиция отсутствует в текущем отборе.",
            "",
            key,
            remedy="Откройте ассортимент и обновите список.",
        )
        for key in sorted(selection - found)
    ]


def parse_groups(rows: Sequence[Row], name: str) -> list[ProductGroup]:
    groups: dict[str, ProductGroup] = {}
    for row in rows:
        key = str(UUID(product_key(row["Ref_Key"])))
        parent = _parent_key(row)
        title = row[name]
        if (
            row["IsFolder"] is not True
            or key == EMPTY_GUID
            or key in groups
            or not isinstance(title, str)
            or not title.strip()
        ):
            raise ValueError("1С вернула некорректную группу товаров.")
        groups[key] = ProductGroup(key, title.strip(), parent)
    return list(groups.values())


def resolve_groups(
    groups: Sequence[ProductGroup], selected: tuple[str, ...], include_subgroups: bool
) -> set[str]:
    product_group_paths(groups)
    allowed = set(selected)
    if missing := allowed.difference(group.key for group in groups):
        raise ValueError(
            f"Не найдены выбранные группы: {len(missing)}. "
            "Откройте ассортимент и обновите список."
        )
    if include_subgroups:
        children: dict[str, list[str]] = {}
        for group in groups:
            children.setdefault(group.parent, []).append(group.key)
        pending = list(allowed)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in allowed:
                    allowed.add(child)
                    pending.append(child)
    return allowed


def product_group_paths(groups: Sequence[ProductGroup]) -> dict[str, str]:
    by_key = {group.key: group for group in groups}
    paths: dict[str, str] = {}
    for group in groups:
        remaining: list[ProductGroup] = []
        seen: set[str] = set()
        key = group.key
        while key in by_key and key not in paths:
            if key in seen:
                raise ValueError("1С вернула циклическую иерархию групп товаров.")
            seen.add(key)
            current = by_key[key]
            remaining.append(current)
            key = current.parent
        path = paths.get(key, "")
        for current in reversed(remaining):
            path = f"{path} / {current.title}" if path else current.title
            paths[current.key] = path
    return paths


def products_in_groups(rows: list[Row], allowed_groups: set[str]) -> list[Row]:
    products: list[Row] = []
    for row in rows:
        if row["IsFolder"] is not False:
            raise ValueError("1С вернула группу вместо товара.")
        if _parent_key(row) in allowed_groups:
            products.append(row)
    return products


def _parent_key(row: Row) -> str:
    value = row["Parent_Key"]
    return EMPTY_GUID if value is None else str(UUID(product_key(value)))


def catalog_entries(
    rows: list[Row], profile: Profile, *, unf_price: bool
) -> tuple[list[tuple[str, Row]], dict[str, str], int, list[CatalogIssue]]:
    issues: list[CatalogIssue] = []
    excluded: dict[str, str] = {}
    if profile.excluded_products:
        excluded_keys = set(profile.excluded_products)
        included = []
        for row in rows:
            key = str(UUID(product_key(row["Ref_Key"])))
            if key in excluded_keys:
                excluded[key] = str(row[profile.name])
            else:
                included.append(row)
        rows = included
        if excluded and not rows:
            raise ValueError(
                f"После исключений не осталось товаров для выгрузки. "
                f"Исключено вручную: {len(excluded)}."
            )
    entries: list[tuple[str, Row]] = []

    if profile.product_key:
        for row in rows:
            raw_key = row.get(profile.product_key)
            try:
                key = product_key(raw_key)
                if profile.exchange_rule or profile.sku_as_plu or unf_price:
                    key = str(UUID(key))
            except ValueError:
                issues.append(
                    CatalogIssue(
                        "product_key_invalid",
                        "Ключ товара",
                        "Не удалось связать карточку с регистрами 1С.",
                        str(row.get(profile.name) or ""),
                        str(row.get("Ref_Key") or ""),
                        repr(raw_key),
                        remedy="Проверьте поле ключа товара в сопоставлении 1С.",
                    )
                )
            else:
                entries.append((key, row))
    else:
        entries = [("", row) for row in rows]

    return entries, excluded, len(rows), issues
