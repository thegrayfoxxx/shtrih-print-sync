"""Выбор действующих цен, проверка периода и перевод суммы в копейки."""

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from .catalog import CatalogIssue
from .settings import MissingPrice, Prices, Profile
from .values import EMPTY_GUID, Row


def price_to_kopecks(value: object, *, allow_zero: bool = False) -> int:
    if type(value) not in (str, int, float, Decimal):
        raise ValueError("Не указана цена за кг.")
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Некорректная цена за кг.") from None
    if (
        not price.is_finite()
        or not 0 <= price <= Decimal("9999.99")
        or (price == 0 and not allow_zero)
    ):
        raise ValueError("Цена за кг вне допустимого диапазона.")
    rounded = price.quantize(Decimal("0.01"))
    if price != rounded:
        raise ValueError("Цена за кг содержит доли копейки.")
    return int(rounded * 100)


def local_price_period(value: datetime, zone: ZoneInfo, raw: str) -> datetime:
    """Переводит локальную дату 1С в UTC, не угадывая часовой пояс машины."""
    first = value.replace(tzinfo=zone, fold=0)
    second = value.replace(tzinfo=zone, fold=1)
    if first.utcoffset() == second.utcoffset():
        return first.astimezone(UTC)
    if any(
        candidate.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != value
        for candidate in (first, second)
    ):
        raise ValueError(
            f"1С вернула несуществующую дату записи цены «{raw}» "
            f"в часовом поясе «{zone}» из-за перехода на летнее время. "
            "Публикуйте даты с часовым поясом."
        )
    raise ValueError(
        f"1С вернула неоднозначную дату записи цены «{raw}» "
        f"в часовом поясе «{zone}» из-за перехода на летнее время. "
        "Публикуйте даты с часовым поясом."
    )


def price_period(
    value: object, *, timezone: str | None, zone_for: Callable[[str], ZoneInfo]
) -> datetime:
    if not isinstance(value, str):
        raise ValueError("1С не вернула дату записи цены.")
    try:
        period = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("1С вернула некорректную дату записи цены.") from None
    try:
        if period.tzinfo is not None:
            return period.astimezone(UTC)
        if timezone is None:
            raise ValueError(
                f"1С вернула дату записи цены «{value}» без часового пояса. "
                "Укажите «Часовой пояс 1С» в подключении ([source].timezone, "
                "например Europe/Moscow) или публикуйте даты со смещением."
            )
        return local_price_period(period, zone_for(timezone), value)
    except OverflowError:
        raise ValueError(
            "Дата записи цены выходит за поддерживаемый диапазон."
        ) from None


def select_prices(
    rows: Sequence[Row],
    source: Prices,
    names: Mapping[str, object],
    *,
    unf: bool,
    parse_period: Callable[[object], datetime],
    cutoff: datetime,
    collect_issues: bool,
) -> tuple[dict[str, Row], dict[str, datetime], set[str], list[CatalogIssue]]:
    issues: list[CatalogIssue] = []
    future_only: set[str] = set()
    latest: dict[str, Row] = {}
    periods: dict[str, datetime] = {}
    ties: set[str] = set()

    for row in rows:
        key = row[source.product_key]
        if not isinstance(key, str):
            continue
        if unf:
            if row["Характеристика_Key"] != EMPTY_GUID:
                continue
            key = str(UUID(key))
        if key not in names:
            continue
        if not source.period:
            if key in latest:
                ties.add(key)
                continue
        else:
            try:
                period = parse_period(row[source.period])
            except ValueError as error:
                if not collect_issues:
                    raise
                issues.append(
                    CatalogIssue(
                        "price_period_invalid",
                        "Цена за кг",
                        str(error),
                        str(names[key] or ""),
                        key,
                    )
                )
                continue
            if period > cutoff:
                future_only.add(key)
                continue
            if key in periods and period < periods[key]:
                continue
            if periods.get(key) == period:
                ties.add(key)
                continue
            ties.discard(key)
            periods[key] = period
        latest[key] = row
    if ties:
        reason = (
            "На последнюю дату у товара несколько цен."
            if source.period
            else "Для одного товара найдено несколько цен."
        )
        if not collect_issues:
            raise ValueError(f"{reason} Проверьте отбор цен.")
        issues.extend(
            CatalogIssue(
                "price_ambiguous",
                "Цена за кг",
                reason,
                str(names[key] or ""),
                key,
                remedy="Проверьте вид цены и отбор цен в ассортименте.",
            )
            for key in sorted(ties)
        )

    return latest, periods, future_only.difference(latest), issues


def price_for_product(
    profile: Profile, price: object, wrong_unit: bool, future_only: bool
) -> tuple[int | None, str]:
    if wrong_unit and profile.prices:
        if profile.prices.skip_wrong_unit:
            return None, "цена указана не за килограмм"
        raise ValueError("Цена указана не за килограмм.")
    legacy_zero = profile.missing_price is MissingPrice.ZERO
    if price is None or (isinstance(price, str) and not price.strip()):
        reason = (
            "не найдена цена по выбранному виду и отбору"
            if profile.prices
            else "не указана цена за кг"
        )
        if future_only:
            reason += " — опубликована только будущая цена"
        if not legacy_zero:
            if profile.missing_price is MissingPrice.SKIP:
                return None, reason
            raise ValueError(f"{reason.capitalize()}.")
        price = 0
    return price_to_kopecks(
        price, allow_zero=legacy_zero or profile.allow_zero_price
    ), ""
