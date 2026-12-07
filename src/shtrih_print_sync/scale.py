"""Правила выгрузки на весы через SDK."""

import os
from dataclasses import dataclass, replace

from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    DeviceError,
    DriverConfig,
    DriverError,
    ExtendedPlu,
    ResponseTimeoutError,
    ScaleClient,
    UdpConfig,
)
from shtrih_print_sdk import ScaleError as SDKError

from .catalog import Product, bounded_integer, label_lines, validate_catalog
from .config import Scale, ScaleTransport


class ScaleError(Exception):
    """Ошибка проверки или выгрузки на весы."""


@dataclass(frozen=True)
class UploadResult:
    confirmed: int
    written: int


def open_scale(scale: Scale, password: str) -> ScaleClient:
    if scale.transport is ScaleTransport.DRIVER and os.name != "nt":
        raise ScaleError("Для работы с официальным DrvLP.dll требуется Windows.")
    if not (1 <= len(password) <= 4 and password.isascii() and password.isdecimal()):
        raise ScaleError("Пароль весов должен содержать от одной до четырёх цифр.")
    config = DriverConfig if scale.transport is ScaleTransport.DRIVER else UdpConfig
    return ScaleClient(
        config(
            host=scale.host,
            port=scale.port,
            local_port=scale.local_port,
            admin_password=password.zfill(4),
        )
    )


def describe_sdk_error(error: SDKError) -> str:
    if isinstance(error, ResponseTimeoutError):
        return "Истекло время ожидания ответа."
    if isinstance(error, DriverError):
        if error.code == -1:
            return "Нет связи с весами."
        return f"Ошибка DrvLP: {error}"
    if isinstance(error, DeviceError):
        description = f" ({error.description})" if error.description else ""
        return f"Весы вернули код {error.code}{description}."
    return str(error)


def check_scale(scale: Scale, password: str) -> int:
    try:
        with open_scale(scale, password) as client:
            return bounded_integer(
                client.read_plu_capacity(), "Вместимость весов", 65535
            )
    except SDKError as error:
        raise ScaleError(describe_sdk_error(error)) from error


def read_matching_plu(client: ScaleClient, desired: ExtendedPlu) -> ExtendedPlu | None:
    try:
        record = client.read_extended_plu(desired.number)
    except DeviceError as error:
        if error.code in (139, 140):
            return None
        raise
    if record.item_code != desired.item_code:
        raise ScaleError(
            f"ПЛУ {desired.number} занят другим товаром (код {record.item_code})."
        )
    return record


def preflight(client: ScaleClient, records: list[ExtendedPlu]) -> None:
    capacity = bounded_integer(client.read_plu_capacity(), "Вместимость весов", 65535)
    if client.read_status().decimal_places != 2:
        raise ScaleError(
            "На весах должно быть настроено два знака после запятой для цен."
        )
    for record in records:
        if record.number > capacity:
            raise ScaleError(
                f"ПЛУ {record.number} превышает вместимость весов ({capacity})."
            )
        read_matching_plu(client, record)
        try:
            assigned = client.find_plu_by_item_code(record.item_code)
        except DeviceError as error:
            if error.code not in (139, 156):
                raise
        else:
            if assigned != record.number:
                raise ScaleError(
                    f"Код товара {record.item_code} уже используется в ПЛУ {assigned}."
                )


def planned_product(product: Product) -> ExtendedPlu:
    first, second = label_lines(product)
    return ExtendedPlu(
        number=product.plu,
        item_code=product.code,
        name=first,
        second_name=second,
        price_minor=product.price_kopecks,
    )


def write_failure(entry: CatalogEntryResult) -> str:
    match entry.status:
        case CatalogEntryStatus.UNKNOWN:
            cause = "результат записи неизвестен"
        case CatalogEntryStatus.ACKNOWLEDGED:
            cause = "запись подтверждена, но данные не удалось проверить"
        case CatalogEntryStatus.VERIFICATION_FAILED:
            cause = "проверка после записи не прошла"
        case CatalogEntryStatus.REJECTED:
            cause = "весы отклонили запись"
        case _:
            cause = "запись не отправлена"
    details = f". {describe_sdk_error(entry.error)}" if entry.error else "."
    return f"ПЛУ {entry.plu_number}: {cause}{details}"


def upload_scale(scale: Scale, password: str, products: list[Product]) -> UploadResult:
    records = [planned_product(product) for product in validate_catalog(products)]
    confirmed = written = 0
    writing = False
    try:
        with open_scale(scale, password) as client:
            preflight(client, records)
            for record in records:
                previous = read_matching_plu(client, record)
                target = record
                if previous is not None:
                    target = replace(
                        previous,
                        name=record.name,
                        second_name=record.second_name,
                        price_minor=record.price_minor,
                        piece_goods=False,
                    )
                if target != previous:
                    writing = True
                    (entry,) = client.upload_catalog([target]).entries
                    if entry.status is not CatalogEntryStatus.VERIFIED:
                        raise ScaleError(write_failure(entry))
                    written += 1
                    writing = False
                confirmed += 1
    except (SDKError, ScaleError) as error:
        progress = (
            f"Выгрузка не завершена. Подтверждено {confirmed} из {len(records)}. "
            if (writing or written) and confirmed < len(records)
            else ""
        )
        message = (
            describe_sdk_error(error) if isinstance(error, SDKError) else str(error)
        )
        raise ScaleError(progress + message) from error
    return UploadResult(confirmed, written)
