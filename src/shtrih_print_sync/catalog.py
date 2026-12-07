"""Подготовка товаров перед обращением к весам."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class Product:
    plu: int
    code: int
    name: str
    price_kopecks: int


def bounded_integer(
    value: object, label: str, maximum: int, *, minimum: int = 1
) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}: ожидается целое число от {minimum} до {maximum}.")
    return value


def price_to_kopecks(value: object) -> int:
    if type(value) not in (str, int, float, Decimal):
        raise ValueError("Не указана цена за кг.")
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Некорректная цена за кг.") from None
    if not price.is_finite() or not 0 < price <= Decimal("9999.99"):
        raise ValueError("Цена за кг вне допустимого диапазона.")
    rounded = price.quantize(Decimal("0.01"))
    if price != rounded:
        raise ValueError("Цена за кг содержит доли копейки.")
    return int(rounded * 100)


def label_lines(product: Product) -> tuple[str, str]:
    name = product.name
    try:
        name.encode("cp1251")
    except UnicodeEncodeError:
        raise ValueError(
            f"ПЛУ {product.plu}: название содержит символы вне Windows-1251."
        ) from None
    if not name.isprintable() or len(name) > 56:
        raise ValueError(
            f"ПЛУ {product.plu}: название должно помещаться в две строки по 28 символов."
        )
    first, second = name[:28].strip(), name[28:].strip()
    if second and name[27] != " " and name[28] != " ":
        head, separator, word = first.rpartition(" ")
        if separator and len(word) + len(second) <= 28:
            first, second = head, word + second
    return first, second


def validate_catalog(products: list[Product]) -> list[Product]:
    if not products:
        raise ValueError("Выборка весовых товаров пуста.")
    seen_plu: set[int] = set()
    seen_codes: set[int] = set()
    for product in products:
        label_lines(product)
        if product.plu in seen_plu:
            raise ValueError(f"Повторяется ПЛУ {product.plu}.")
        if product.code in seen_codes:
            raise ValueError(f"Повторяется код товара {product.code}.")
        seen_plu.add(product.plu)
        seen_codes.add(product.code)
    return sorted(products, key=lambda product: product.plu)
