"""Общая сверка для плана и обоих режимов выгрузки."""

from collections.abc import Callable
from contextlib import ExitStack
from functools import partial

from shtrih_print_sdk import ScaleClient
from shtrih_print_sdk import ScaleError as SDKError

from ...application.results import WritePlanEntry
from ...domain.catalog import Product, validate_catalog
from ...domain.settings import Scale
from ...domain.values import bounded_integer
from ..diagnostics.trace import Trace, step
from . import client as connection
from .client import (
    OpenScale,
    PluConflict,
    ScaleError,
    ScaleReader,
    check_item_code,
    describe_sdk_error,
    read_matching_plu,
)
from .descriptions import check_descriptions
from .records import CheckedRecord, planned_product, target_plu


def _check_product(
    reader: ScaleReader, product: Product, scale: Scale, *, capacity: int
) -> CheckedRecord:
    read = reader.read
    trace = reader.trace
    record = planned_product(product)
    previous = None
    try:
        if record.number > capacity:
            raise PluConflict(
                f"ПЛУ {record.number} превышает вместимость весов ({capacity})."
            )
        previous = read(
            "Чтение расширенного ПЛУ",
            partial(read_matching_plu, desired=record),
            plu=record.number,
        )
        if scale.verify_item_code and (
            previous is None or not scale.lookup_new_plu_only
        ):
            read(
                "Поиск по коду товара",
                partial(check_item_code, record=record),
                plu=record.number,
            )
    except PluConflict as error:
        if not reader.collect_conflicts:
            raise
        if trace:
            trace.note(str(error), plu=record.number, level="WARNING")
        return CheckedRecord(previous, None, str(error))
    target = target_plu(
        product, record, previous, upload_shelf_life=scale.upload_shelf_life
    )
    return CheckedRecord(previous, target)


def open_checked_scale(
    session: ExitStack,
    scale: Scale,
    password: str,
    products: list[Product],
    trace: Trace | None,
    *,
    on_progress: Callable[[str], None] | None = None,
    opener: OpenScale | None = None,
    collect_conflicts: bool = False,
) -> tuple[ScaleClient, list[CheckedRecord]]:
    """Прочитать и проверить записи; при обычной выгрузке остановиться на конфликте."""
    report = on_progress or (lambda _message: None)
    report("Подключение к весам…")
    reader = ScaleReader(
        session,
        scale,
        password,
        trace=trace,
        collect_conflicts=collect_conflicts,
        opener=opener or connection.open_scale,
    )
    read = reader.read
    checked: list[CheckedRecord] = []

    with step(trace, "Проверка перед записью"):
        report("Сверка ассортимента с весами…")
        capacity = bounded_integer(
            read("Чтение вместимости ПЛУ", lambda device: device.read_plu_capacity()),
            "Вместимость весов",
            65535,
        )
        status = read("Чтение статуса весов", lambda device: device.read_status())
        if status.decimal_places != 2:
            raise ScaleError(
                "На весах должно быть настроено два знака после запятой для цен."
            )
        count = len(products)
        progress_step = max(1, count // 10)
        for position, product in enumerate(products, 1):
            checked.append(_check_product(reader, product, scale, capacity=capacity))
            if position == count or position % progress_step == 0:
                report(f"Сверка ассортимента: {position} из {count}…")
        if scale.upload_descriptions:
            check_descriptions(reader, products, checked, report=report)
    return reader.client, checked


def plan_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    opener: OpenScale | None = None,
    trace: Trace | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[WritePlanEntry, ...]:
    """Сверить записи с весами, не включая быструю загрузку и не записывая ПЛУ."""
    products = validate_catalog(products)
    try:
        with ExitStack() as session:
            _, checked = open_checked_scale(
                session,
                scale,
                password,
                products,
                trace,
                on_progress=on_progress,
                collect_conflicts=True,
                opener=opener or connection.open_scale,
            )
    except SDKError as error:
        raise ScaleError(f"Открытие канала: {describe_sdk_error(error)}") from error
    return tuple(
        _plan_entry(product, record, scale)
        for product, record in zip(products, checked, strict=True)
    )


def _plan_entry(
    product: Product, record: CheckedRecord, scale: Scale
) -> WritePlanEntry:
    previous, target = record.previous, record.target
    price = previous.price_minor if previous is not None else None
    if target is None:
        return WritePlanEntry(product, "conflict", price, record.conflict)
    if previous is None:
        additions = []
        if scale.upload_shelf_life and product.shelf_life_days is not None:
            additions.append(f"срок годности: {target.shelf_life_days} дн.")
        if target.message_number:
            additions.append("описание: записать")
        return WritePlanEntry(product, "new", reason=", ".join(additions))
    preserved = []
    if (
        not scale.upload_shelf_life or product.shelf_life_days is None
    ) and previous.shelf_life_days:
        preserved.append(f"срок годности: оставить {previous.shelf_life_days} дн.")
    if (
        scale.upload_descriptions
        and product.description is None
        and previous.message_number
    ):
        preserved.append("описание: оставить прежнее")
    if target == previous and not record.message_changes:
        return WritePlanEntry(product, "unchanged", price, ", ".join(preserved))
    changes = []
    if (previous.name, previous.second_name) != (target.name, target.second_name):
        changes.append("наименование")
    if previous.piece_goods != target.piece_goods:
        changes.append("признак весового товара")
    if previous.shelf_life_days != target.shelf_life_days:
        changes.append(
            f"срок годности: {previous.shelf_life_days} → {target.shelf_life_days} дн."
        )
    if previous.message_number != target.message_number or record.message_changes:
        changes.append(
            "описание: обновить" if target.message_number else "описание: очистить"
        )
    return WritePlanEntry(product, "changed", price, ", ".join([*changes, *preserved]))
