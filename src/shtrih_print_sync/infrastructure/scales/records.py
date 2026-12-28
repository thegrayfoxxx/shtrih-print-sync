"""Проверенная запись и поля ПЛУ, которыми управляет выгрузка."""

from dataclasses import dataclass, replace

from shtrih_print_sdk import (
    ExtendedPlu,
    MessageLine,
)

from ...domain.catalog import Product
from ...domain.labels import label_lines


@dataclass(frozen=True)
class CheckedRecord:
    previous: ExtendedPlu | None
    target: ExtendedPlu | None
    conflict: str = ""
    message_changes: tuple[MessageLine, ...] = ()


def planned_product(product: Product) -> ExtendedPlu:
    first, second = label_lines(product)
    return ExtendedPlu(
        number=product.plu,
        item_code=product.code,
        name=first,
        second_name=second,
        price_minor=product.price_kopecks,
        shelf_life_days=product.shelf_life_days or 0,
    )


def target_plu(
    product: Product,
    desired: ExtendedPlu,
    previous: ExtendedPlu | None,
    *,
    upload_shelf_life: bool,
) -> ExtendedPlu:
    if previous is None:
        return desired if upload_shelf_life else replace(desired, shelf_life_days=0)
    return replace(
        previous,
        name=desired.name,
        second_name=desired.second_name,
        price_minor=desired.price_minor,
        shelf_life_days=desired.shelf_life_days
        if upload_shelf_life and product.shelf_life_days is not None
        else previous.shelf_life_days,
        piece_goods=False,
    )
