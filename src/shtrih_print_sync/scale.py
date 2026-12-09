"""Правила выгрузки на весы через SDK."""

import os
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from time import monotonic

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
    error_level: str | Callable[[Exception], str] = "ERROR",
) -> Generator[None]:
    try:
        with step(trace, label, plu=plu, verbose=verbose, error_level=error_level):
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
                    trace.note(
                        "Поиск по коду не выполнен: ПЛУ недоступен.",
                        plu=plu,
                        level="WARNING",
                    )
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


def check_item_code(client: ScaleClient, record: ExtendedPlu) -> None:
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
    *,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[ScaleClient, list[ExtendedPlu]]:
    """Проверить весь ассортимент и вернуть открытый сеанс и изменённые записи."""
    report = on_progress or (lambda _message: None)
    report("Подключение к весам…")
    client = session.enter_context(open_scale(scale, password))
    retries = scale.udp_read_retries if scale.transport is ScaleTransport.UDP else 0

    def read[T](
        label: str, operation: Callable[[ScaleClient], T], *, plu: int | None = None
    ) -> T:
        nonlocal client
        attempt = 0

        def read_error_level(error: Exception) -> str:
            if attempt < retries and isinstance(error, ResponseTimeoutError):
                return "WARNING"
            return "ERROR"

        while True:
            try:
                with scale_step(
                    trace,
                    label,
                    plu=plu,
                    verbose=plu is not None,
                    error_level=read_error_level,
                ):
                    return operation(client)
            except ScaleError as error:
                if attempt >= retries or not isinstance(
                    error.__cause__, ResponseTimeoutError
                ):
                    raise
            attempt += 1
            if trace:
                trace.note(
                    f"Таймаут чтения. Повтор запроса в новом UDP-сеансе "
                    f"({attempt} из {retries}).",
                    plu=plu,
                    level="WARNING",
                )
            # SDK закрывает UDP-сеанс после таймаута ответа.
            with scale_step(trace, "Открытие нового UDP-сеанса", plu=plu):
                session.close()
                client = session.enter_context(open_scale(scale, password))

    changes: list[ExtendedPlu] = []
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
        count = len(records)
        progress_step = max(1, count // 10)
        for position, record in enumerate(records, 1):
            if record.number > capacity:
                raise ScaleError(
                    f"ПЛУ {record.number} превышает вместимость весов ({capacity})."
                )
            previous = read(
                "Чтение расширенного ПЛУ",
                partial(read_matching_plu, desired=record),
                plu=record.number,
            )
            if previous is None or not scale.lookup_new_plu_only:
                read(
                    "Поиск по коду товара",
                    partial(check_item_code, record=record),
                    plu=record.number,
                )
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
                changes.append(target)
            if position == count or position % progress_step == 0:
                report(f"Сверка ассортимента: {position} из {count}…")
    return client, changes


@contextmanager
def fast_load_mode(
    session: ExitStack,
    client: ScaleClient,
    scale: Scale,
    password: str,
    trace: Trace | None,
) -> Generator[None]:
    failure: BaseException | None = None
    try:
        with scale_step(trace, "Включение режима быстрой загрузки"):
            client.set_fast_load(True)
        yield
    except BaseException as error:
        failure = error
        raise
    finally:
        # Даже если ответ на включение потерян, весы могли принять команду.
        try:
            with scale_step(
                trace, "Выключение режима быстрой загрузки", error_level="WARNING"
            ):
                client.set_fast_load(False)
        except ScaleError:
            # DrvLP может вернуть ошибку при закрытии, даже если его процесс
            # уже остановлен. Это не должно мешать открыть новое соединение.
            with (
                suppress(ScaleError, OSError),
                scale_step(trace, "Закрытие прежнего канала", error_level="WARNING"),
            ):
                session.close()
            try:
                # После таймаута сеанс может быть закрыт. Повторяем только
                # выключение режима, не запись товаров.
                with scale_step(trace, "Выключение быстрой загрузки в новом сеансе"):
                    recovery = session.enter_context(open_scale(scale, password))
                    recovery.set_fast_load(False)
            except (OSError, ScaleError) as error:
                message = (
                    "Не удалось подтвердить выключение режима быстрой загрузки. "
                    "Если режим ещё активен, нажмите «Отмена» на весах."
                )
                if isinstance(failure, Exception):
                    raise ScaleError(f"{failure}\n{message}") from failure
                if failure is not None:
                    failure.add_note(message)
                else:
                    raise ScaleError(f"Данные записаны и сверены. {message}") from error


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
        case CatalogEntryStatus.SKIPPED:
            cause = "весы пропустили запись"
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
    on_progress: Callable[[str], None] | None = None,
) -> UploadResult:
    return _upload_scale(
        scale, password, products, trace=trace, batch=False, on_progress=on_progress
    )


def upload_scale_batch(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> UploadResult:
    return _upload_scale(
        scale, password, products, trace=trace, batch=True, on_progress=on_progress
    )


def _upload_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None,
    batch: bool,
    on_progress: Callable[[str], None] | None = None,
) -> UploadResult:
    report = on_progress or (lambda _message: None)
    with step(trace, "Подготовка записей весов"):
        records = [planned_product(product) for product in validate_catalog(products)]
    total = len(records)
    confirmed = written = 0
    writing = False
    try:
        with ExitStack() as session:
            client, changes = open_checked_scale(
                session, scale, password, records, trace, on_progress=on_progress
            )
            confirmed = len(records) - len(changes)
            if not changes:
                report(f"Изменений нет: подтверждено {confirmed} из {total}.")
                return UploadResult(confirmed, 0)
            upload = client.upload_catalog_blocks if batch else client.upload_catalog
            groups = (changes,) if batch else ([record] for record in changes)
            remaining = len(changes)
            if batch:
                report(
                    f"Запись блока изменённых ПЛУ: {len(changes)} и контрольное чтение…"
                )
            else:
                report(f"Запись и проверка изменённых ПЛУ: {len(changes)}…")
            progress_step = max(1, len(changes) // 10)
            last_report = monotonic()

            def report_write(done: int, *, force: bool = False) -> None:
                nonlocal last_report
                now = monotonic()
                if (
                    force
                    or done == 1
                    or done == len(changes)
                    or done % progress_step == 0
                    or now - last_report >= 0.5
                ):
                    report(f"Запись и проверка: подтверждено {confirmed} из {total}.")
                    last_report = now

            with (
                fast_load_mode(session, client, scale, password, trace)
                if scale.fast_load
                else nullcontext()
            ):
                for position, group in enumerate(groups, 1):
                    remaining -= len(group)
                    writing = True
                    with scale_step(
                        trace,
                        "Запись блоками и контрольное чтение"
                        if batch
                        else "Запись и контрольное чтение",
                        plu=None if batch else group[0].number,
                        verbose=not batch,
                    ):
                        entries = upload(group).entries
                        verified = sum(
                            entry.status is CatalogEntryStatus.VERIFIED
                            for entry in entries
                        )
                        written += verified
                        confirmed += verified
                        if verified != len(group):
                            report_write(position, force=True)
                            raise ScaleError(
                                _report_write_failures(entries, remaining, trace)
                            )
                    writing = False
                    report_write(position)
    except (SDKError, ScaleError) as error:
        progress = (
            f"Выгрузка не завершена. Подтверждено {confirmed} из {len(records)}. "
            f"Записано и сверено: {written}. "
            if (writing or written) and confirmed < len(records)
            else ""
        )
        message = (
            f"Открытие канала: {describe_sdk_error(error)}"
            if isinstance(error, SDKError)
            else str(error)
        )
        if progress and trace:
            trace.note(progress.rstrip(), level="ERROR")
        raise ScaleError(progress + message) from error
    return UploadResult(confirmed, written)


def _report_write_failures(
    entries: tuple[CatalogEntryResult, ...], not_sent: int, trace: Trace | None
) -> str:
    failures: list[str] = []
    for entry in entries:
        if entry.status is CatalogEntryStatus.VERIFIED:
            continue
        failures.append(write_failure(entry))
        if entry.status in (CatalogEntryStatus.NOT_SENT, CatalogEntryStatus.SKIPPED):
            not_sent += 1
            if entry.error is None:
                continue
        if trace:
            detail = f" ({error_summary(entry.error)})" if entry.error else ""
            trace.note(
                f"Результат записи: {entry.status.name}{detail}.",
                plu=entry.plu_number,
                level="ERROR",
            )
    if not_sent:
        message = f"Не отправлено на запись: {not_sent}."
        failures.append(message)
        if trace:
            trace.note(message, level="ERROR")
    return "\n".join(failures)
