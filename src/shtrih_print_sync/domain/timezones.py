"""Часовые пояса источников для разбора локальных дат цен."""

from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@cache
def iana_timezone(name: str) -> ZoneInfo:
    """Часовой пояс IANA для дат цен без смещения."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"«source.timezone»: неизвестный часовой пояс «{name}». "
            "Укажите название IANA, например Europe/Moscow."
        ) from None
