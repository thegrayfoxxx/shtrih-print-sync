from collections.abc import Mapping
from uuid import UUID

type Row = Mapping[str, object]


EMPTY_GUID = str(UUID(int=0))


def bounded_integer(
    value: object, label: str, maximum: int, *, minimum: int = 1
) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}: ожидается целое число от {minimum} до {maximum}.")
    return value


def product_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Пустой ключ товара для связи с регистрами.")
    return value
