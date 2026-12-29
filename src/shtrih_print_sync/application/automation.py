"""Правила допуска к фоновой выгрузке. Никаких обращений к устройствам."""

from dataclasses import dataclass, field

from ..domain.catalog import CatalogResult
from ..domain.schedule import Schedule
from ..domain.settings import Scale, ScaleTransport


@dataclass
class Snapshot:
    # Ключи строковые, чтобы сериализация JSON не меняла результат сравнения.
    prices: dict[str, int] = field(default_factory=dict)
    goods: dict[str, list[str | int | None]] = field(default_factory=dict)


def snapshot(result: CatalogResult, scale: Scale) -> Snapshot:
    if not result.products or result.skipped or result.zero_price_count:
        raise ValueError(
            "Пустой ассортимент, пропуски или нулевые цены. Нужна проверка."
        )
    if any(issue.action != "warning" for issue in result.issues):
        raise ValueError("Устраните ошибки подготовки ассортимента.")
    if not scale.verify_plu or (
        scale.upload_descriptions and not scale.verify_messages
    ):
        raise ValueError(
            "Для автовыгрузки включите проверку записываемых ПЛУ и описаний."
        )
    if scale.transport != ScaleTransport.UDP:
        raise ValueError(
            "Фоновая работа DrvLP пока не проверена. Используйте ручной обмен."
        )
    data = Snapshot()
    for product in result.products:
        key = str(product.plu)
        data.prices[key] = product.price_kopecks
        data.goods[key] = [
            product.code,
            product.name,
            product.shelf_life_days if scale.upload_shelf_life else None,
            product.description if scale.upload_descriptions else None,
        ]
    return data


def mass_change(old: Snapshot, new: Snapshot, rule: Schedule) -> bool:
    common = [
        key
        for key in old.prices.keys() & new.prices.keys()
        if old.goods[key][0] == new.goods[key][0] and old.prices[key] > 0
    ]
    changed = sum(
        abs(new.prices[key] - old.prices[key]) * 100 >= old.prices[key] * rule.percent
        for key in common
    )
    return bool(common) and changed * 100 >= rule.share * len(common)


def price_warning(
    old: Snapshot, new: Snapshot, rules: list[Schedule], actual: Snapshot | None = None
) -> str:
    reactions = {
        rule.reaction
        for rule in rules
        if mass_change(old, new, rule)
        or (actual is not None and mass_change(actual, new, rule))
    }
    if "stop" in reactions:
        raise ValueError(
            "Массовая переоценка. Проверьте план и выполните выгрузку вручную."
        )
    if "warn" in reactions:
        return "Предупреждение: массовая переоценка."
    return "Массовая переоценка." if reactions else ""
