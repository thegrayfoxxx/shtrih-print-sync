"""Правила выгрузки на весы через SDK."""

import os
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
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
from .diagnostics import Trace, error_summary, step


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
            timeout=scale.timeout,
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


@contextmanager
def scale_step(
    trace: Trace | None,
    label: str,
    *,
    plu: int | None = None,
    verbose: bool = False,
) -> Generator[None]:
    try:
        with step(trace, label, plu=plu, verbose=verbose):
            yield
    except SDKError as error:
        prefix = f"ПЛУ {plu} · " if plu is not None else ""
        raise ScaleError(f"{prefix}{label}: {describe_sdk_error(error)}") from error


def check_scale(scale: Scale, password: str, *, trace: Trace | None = None) -> int:
    try:
        with (
            open_scale(scale, password) as client,
            scale_step(trace, "Чтение вместимости ПЛУ"),
        ):
            return bounded_integer(
                client.read_plu_capacity(), "Вместимость весов", 65535
            )
    except SDKError as error:
        raise ScaleError(f"Открытие канала: {describe_sdk_error(error)}") from error


def diagnose_scale(
    scale: Scale, password: str, plu: int, *, trace: Trace | None = None
) -> str:
    plu = bounded_integer(plu, "ПЛУ", 65535)
    lines: list[str] = []
    try:
        with open_scale(scale, password) as client:
            try:
                with scale_step(trace, "Чтение вместимости ПЛУ"):
                    capacity = client.read_plu_capacity()
                lines.append(f"Вместимость ПЛУ: {capacity}.")
            except ScaleError as error:
                lines.append(str(error))
            try:
                with scale_step(trace, "Чтение статуса весов"):
                    status = client.read_status()
                lines.append(
                    f"Статус прочитан. Знаков после запятой: {status.decimal_places}."
                )
            except ScaleError as error:
                lines.append(str(error))
            try:
                with scale_step(trace, "Чтение расширенного ПЛУ", plu=plu):
                    product = client.read_extended_plu(plu)
                lines.append(f"ПЛУ {plu} прочитан.")
            except ScaleError as error:
                cause = error.__cause__
                if isinstance(cause, DeviceError) and cause.code in (139, 140):
                    lines.append(
                        f"ПЛУ {plu} не записан на весах. Укажите существующий номер."
                    )
                else:
                    lines.append(str(error))
                lines.append("Поиск по коду не выполнен: не удалось прочитать ПЛУ.")
                if trace:
                    trace.note("Поиск по коду не выполнен: ПЛУ недоступен.", plu=plu)
            else:
                try:
                    with scale_step(trace, "Поиск по коду товара", plu=plu):
                        assigned = client.find_plu_by_item_code(product.item_code)
                    lines.append(
                        f"Поиск по коду вернул ПЛУ {assigned}."
                        if assigned == plu
                        else f"Несовпадение: поиск по коду вернул ПЛУ {assigned}, ожидался {plu}."
                    )
                except ScaleError as error:
                    lines.append(str(error))
    except SDKError as error:
        raise ScaleError(f"Открытие канала: {describe_sdk_error(error)}") from error
    return "\n".join(lines)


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


def preflight(
    client: ScaleClient, records: list[ExtendedPlu], trace: Trace | None = None
) -> None:
    with scale_step(trace, "Чтение вместимости ПЛУ"):
        capacity = bounded_integer(
            client.read_plu_capacity(), "Вместимость весов", 65535
        )
    with scale_step(trace, "Чтение статуса весов"):
        if client.read_status().decimal_places != 2:
            raise ScaleError(
                "На весах должно быть настроено два знака после запятой для цен."
            )
    for record in records:
        if record.number > capacity:
            raise ScaleError(
                f"ПЛУ {record.number} превышает вместимость весов ({capacity})."
            )
        with scale_step(
            trace, "Чтение расширенного ПЛУ", plu=record.number, verbose=True
        ):
            read_matching_plu(client, record)
        with scale_step(trace, "Поиск по коду товара", plu=record.number, verbose=True):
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


def open_checked_scale(
    session: ExitStack,
    scale: Scale,
    password: str,
    records: list[ExtendedPlu],
    trace: Trace | None,
    skip_preflight: bool = False,
) -> ScaleClient:
    client = session.enter_context(open_scale(scale, password))
    if skip_preflight:
        return client
    try:
        with step(trace, "Проверка перед записью"):
            preflight(client, records, trace)
        return client
    except ScaleError as error:
        if scale.transport is not ScaleTransport.UDP or not isinstance(
            error.__cause__, ResponseTimeoutError
        ):
            raise
    # После таймаута SDK закрывает UDP-сеанс. Выгрузка ещё не началась:
    # можно заново выполнить проверку, но нельзя повторять так запись.
    session.close()
    if trace:
        trace.note("Таймаут чтения. Один повтор проверки в новом UDP-сеансе.")
    client = session.enter_context(open_scale(scale, password))
    with step(trace, "Повторная проверка перед записью"):
        preflight(client, records, trace)
    return client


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


def upload_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None = None,
    skip_preflight: bool = False,
) -> UploadResult:
    with step(trace, "Подготовка записей весов"):
        records = [planned_product(product) for product in validate_catalog(products)]
    confirmed = written = 0
    writing = False
    try:
        with ExitStack() as session:
            client = open_checked_scale(
                session, scale, password, records, trace, skip_preflight=skip_preflight
            )
            for record in records:
                with scale_step(
                    trace,
                    "Перечитывание перед записью",
                    plu=record.number,
                    verbose=True,
                ):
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
                    with scale_step(
                        trace,
                        "Запись и контрольное чтение",
                        plu=record.number,
                        verbose=True,
                    ):
                        (entry,) = client.upload_catalog([target]).entries
                        if entry.status is not CatalogEntryStatus.VERIFIED:
                            if trace:
                                status = entry.status.name
                                detail = (
                                    f" ({error_summary(entry.error)})"
                                    if entry.error
                                    else ""
                                )
                                trace.note(
                                    f"Результат записи: {status}{detail}.",
                                    plu=record.number,
                                )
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
            f"Открытие канала: {describe_sdk_error(error)}"
            if isinstance(error, SDKError)
            else str(error)
        )
        raise ScaleError(progress + message) from error
    return UploadResult(confirmed, written)


def upload_scale_batch(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None = None,
    skip_preflight: bool = False,
) -> UploadResult:
    with step(trace, "Подготовка записей весов"):
        records = [planned_product(product) for product in validate_catalog(products)]
    try:
        with ExitStack() as session:
            client = open_checked_scale(
                session, scale, password, records, trace, skip_preflight=skip_preflight
            )
            with scale_step(
                trace, "Запись каталога и контрольное чтение", verbose=True
            ):
                entries = client.upload_catalog(records).entries
    except (SDKError, ScaleError) as error:
        message = (
            f"Открытие канала: {describe_sdk_error(error)}"
            if isinstance(error, SDKError)
            else str(error)
        )
        raise ScaleError(message) from error
    confirmed = written = 0
    failures: list[str] = []
    for entry in entries:
        if entry.status is CatalogEntryStatus.VERIFIED:
            confirmed += 1
            written += 1
        elif entry.status is CatalogEntryStatus.ACKNOWLEDGED:
            confirmed += 1
        else:
            failures.append(write_failure(entry))
            if trace:
                detail = f" ({error_summary(entry.error)})" if entry.error else ""
                trace.note(
                    f"Результат записи: {entry.status.name}{detail}.",
                    plu=entry.plu_number,
                )
    if failures:
        raise ScaleError(
            f"Выгрузка не завершена. Подтверждено {confirmed} из {len(records)}. "
            + "\n".join(failures)
        )
    return UploadResult(confirmed, written)
