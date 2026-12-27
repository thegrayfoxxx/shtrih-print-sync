from typing import TYPE_CHECKING

from .values import Row, bounded_integer

if TYPE_CHECKING:
    from .catalog import Product
    from .settings import Profile

LABEL_LINE_LENGTH = 28
LABEL_NAME_LENGTH = 2 * LABEL_LINE_LENGTH
MAX_SHELF_LIFE_DAYS = 9999


def label_lines(product: "Product") -> tuple[str, str]:
    name = product.name
    try:
        name.encode("cp1251")
    except UnicodeEncodeError:
        raise ValueError(
            f"ПЛУ {product.plu}: название содержит символы вне Windows-1251."
        ) from None
    if not name.isprintable() or len(name) > LABEL_NAME_LENGTH:
        raise ValueError(
            f"ПЛУ {product.plu}: название должно помещаться в две строки по 28 символов."
        )
    width = LABEL_LINE_LENGTH
    first, second = name[:width].strip(), name[width:].strip()
    if second and name[width - 1] != " " and name[width] != " ":
        head, separator, word = first.rpartition(" ")
        if separator and len(word) + len(second) <= width:
            first, second = head, word + second
    return first, second


def shelf_life_days(profile: "Profile", row: Row) -> int | None:
    field, unit_field = profile.shelf_life_field, profile.shelf_life_unit_field
    if not field or field not in row or (unit_field and unit_field not in row):
        return None
    value = row[field]
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    amount = bounded_integer(value, "Срок годности", MAX_SHELF_LIFE_DAYS, minimum=0)
    if amount == 0:
        return 0
    unit = row[unit_field] if unit_field else profile.shelf_life_unit
    match unit:
        case "День" | "Сутки" | "days":
            days = amount
        case "Месяц" | "months":
            days = amount * 30
        case _:
            raise ValueError(f"Не поддерживается единица срока годности: {unit!r}.")
    return bounded_integer(days, "Срок годности в днях", MAX_SHELF_LIFE_DAYS)


def label_description(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Описание товара должно быть текстом.")
    return value
