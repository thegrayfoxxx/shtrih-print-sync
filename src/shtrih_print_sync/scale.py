"""Правила выгрузки на весы через SDK."""

import os
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from textwrap import wrap
from time import monotonic
from typing import Literal

from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    DeviceError,
    DriverConfig,
    DriverError,
    ExtendedPlu,
    MessageLine,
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


class PluConflict(ScaleError):
    """Запись конкретного ПЛУ заблокирована проверкой."""


type WritePlanStatus = Literal["new", "changed", "unchanged", "conflict"]


@dataclass(frozen=True)
class WritePlanEntry:
    product: Product
    status: WritePlanStatus
    previous_price: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class CheckedRecord:
    previous: ExtendedPlu | None
    target: ExtendedPlu | None
    conflict: str = ""
    message_changes: tuple[MessageLine, ...] = ()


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
        raise PluConflict(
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
            raise PluConflict(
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
        shelf_life_days=product.shelf_life_days or 0,
    )


def description_lines(description: str, plu: int) -> list[str]:
    lines: list[str] = []
    for paragraph in description.strip().splitlines():
        text = paragraph.expandtabs().strip()
        try:
            text.encode("cp1251")
        except UnicodeEncodeError:
            raise PluConflict(
                f"ПЛУ {plu}: описание содержит символы вне Windows-1251."
            ) from None
        if text and not text.isprintable():
            raise PluConflict(f"ПЛУ {plu}: описание содержит непечатаемые символы.")
        lines.extend(wrap(text, 50, break_on_hyphens=False) or [""])
    return lines


def check_description(
    record: CheckedRecord,
    description: str,
    message_capacity: int,
    line_count: int,
    shared_numbers: set[int],
    read_line: Callable[[int, int], MessageLine],
) -> CheckedRecord:
    target = record.target
    assert target is not None
    plu = target.number
    if plu in shared_numbers or target.message_number not in (0, plu):
        raise PluConflict(f"ПЛУ {plu}: нужна отдельная ячейка сообщения с номером ПЛУ.")
    if not line_count or plu > message_capacity:
        raise PluConflict(
            f"ПЛУ {plu}: в раскладке весов нет ячейки сообщения с этим номером."
        )
    lines = description_lines(description, plu)
    if len(lines) > line_count:
        raise PluConflict(
            f"ПЛУ {plu}: описание занимает {len(lines)} строк, "
            f"а раскладка вмещает {line_count}."
        )
    changes = []
    padded = [*lines, *([""] * (line_count - len(lines)))]
    for number, text in enumerate(padded, 1):
        desired = MessageLine(message_number=plu, line_number=number, text=text)
        if read_line(plu, number) != desired:
            changes.append(desired)
    return CheckedRecord(
        record.previous,
        replace(target, message_number=plu if lines else 0),
        message_changes=tuple(changes),
    )


def open_checked_scale(
    session: ExitStack,
    scale: Scale,
    password: str,
    products: list[Product],
    trace: Trace | None,
    *,
    on_progress: Callable[[str], None] | None = None,
    collect_conflicts: bool = False,
) -> tuple[ScaleClient, list[CheckedRecord]]:
    """Прочитать и проверить записи; при обычной выгрузке остановиться на конфликте."""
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
            if collect_conflicts and isinstance(error, PluConflict):
                return "WARNING"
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

    checked: list[CheckedRecord] = []

    def read_line(plu: int, number: int) -> MessageLine:
        return read(
            "Чтение строки описания",
            lambda device: device.read_message_line(plu, number),
            plu=plu,
        )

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
            record = planned_product(product)
            if not scale.upload_shelf_life:
                record = replace(record, shelf_life_days=0)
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
                if not collect_conflicts:
                    raise
                checked.append(CheckedRecord(previous, None, str(error)))
                if trace:
                    trace.note(str(error), plu=record.number, level="WARNING")
            else:
                target = (
                    record
                    if previous is None
                    else replace(
                        previous,
                        name=record.name,
                        second_name=record.second_name,
                        price_minor=record.price_minor,
                        shelf_life_days=(
                            previous.shelf_life_days
                            if not scale.upload_shelf_life
                            or product.shelf_life_days is None
                            else record.shelf_life_days
                        ),
                        piece_goods=False,
                    )
                )
                checked.append(CheckedRecord(previous, target))
            if position == count or position % progress_step == 0:
                report(f"Сверка ассортимента: {position} из {count}…")
        if scale.upload_descriptions:
            candidates = [
                (index, product, record)
                for index, (product, record) in enumerate(
                    zip(products, checked, strict=True)
                )
                if record.target is not None
                and product.description is not None
                and (
                    product.description.strip()
                    or record.target.message_number == product.plu
                )
            ]
            if candidates:
                report("Сверка описаний на весах…")
                message_capacity = read(
                    "Чтение вместимости сообщений",
                    lambda device: device.read_message_capacity(),
                )
                line_count = read(
                    "Чтение числа строк сообщения",
                    lambda device: device.read_message_line_count(),
                )
                shared_numbers = {
                    record.previous.message_number
                    for record in checked
                    if record.previous is not None
                    and record.previous.message_number
                    not in (0, record.previous.number)
                }
                for index, product, record in candidates:
                    assert product.description is not None
                    try:
                        checked[index] = check_description(
                            record,
                            product.description,
                            message_capacity,
                            line_count,
                            shared_numbers,
                            read_line,
                        )
                    except PluConflict as error:
                        if not collect_conflicts:
                            raise
                        checked[index] = CheckedRecord(
                            record.previous, None, str(error)
                        )
                        if trace:
                            trace.note(str(error), plu=product.plu, level="WARNING")
    return client, checked


def plan_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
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
                    raise ScaleError(f"Данные записаны. {message}") from error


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


def write_descriptions(
    client: ScaleClient,
    lines: list[MessageLine],
    *,
    batch: bool,
    verify: bool,
    trace: Trace | None,
) -> None:
    if not lines:
        return
    label = "Запись и сверка описаний" if verify else "Запись описаний"
    with scale_step(
        trace,
        f"{label} блоками" if batch else label,
        plu=None if batch else lines[0].message_number,
    ):
        if batch:
            options = {} if verify else {"verify": False}
            result = client.upload_messages(lines, **options)
            expected_status = (
                CatalogEntryStatus.VERIFIED
                if verify
                else CatalogEntryStatus.ACKNOWLEDGED
            )
            for accepted, entry in enumerate(result.entries):
                if entry.status is not expected_status:
                    detail = (
                        f" ({describe_sdk_error(entry.error)})" if entry.error else ""
                    )
                    raise ScaleError(
                        f"ПЛУ {entry.message_number}: не подтверждена строка описания "
                        f"{entry.line_number}{detail}. "
                        f"Строк описаний подтверждено: {accepted} из {len(lines)}."
                    )
        else:
            for accepted, line in enumerate(lines):
                try:
                    client.write_message_line(line)
                    if (
                        not verify
                        or client.read_message_line(
                            line.message_number, line.line_number
                        )
                        == line
                    ):
                        continue
                except SDKError as error:
                    detail = describe_sdk_error(error)
                    cause = error
                else:
                    detail = "данные не совпали после записи"
                    cause = None
                raise ScaleError(
                    f"Строка описания {line.line_number}: {detail}. "
                    f"Строк описания подтверждено: {accepted} из {len(lines)}."
                ) from cause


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
        products = validate_catalog(products)
    total = len(products)
    verify_writes = True
    confirmed = written = 0
    description_lines_written = 0
    writing = False
    try:
        with ExitStack() as session:
            client, checked = open_checked_scale(
                session, scale, password, products, trace, on_progress=on_progress
            )
            changes = [
                record
                for record in checked
                if record.target != record.previous or record.message_changes
            ]
            confirmed = total - len(changes)
            if not changes:
                report(f"Изменений нет: подтверждено {confirmed} из {total}.")
                return UploadResult(confirmed, 0)
            plu_changes = sum(record.target != record.previous for record in changes)
            has_descriptions = any(record.message_changes for record in changes)
            verify_writes = (not plu_changes or scale.verify_plu) and (
                not has_descriptions or scale.verify_messages
            )
            upload = client.upload_catalog_blocks if batch else client.upload_catalog
            groups = (changes,) if batch else ([record] for record in changes)
            remaining = len(changes)
            if has_descriptions or not scale.verify_plu:
                report(f"Обновление товаров на весах: {len(changes)}…")
            elif batch:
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
                    action = "Запись и проверка" if verify_writes else "Выгрузка"
                    report(f"{action}: подтверждено {confirmed} из {total}.")
                    last_report = now

            with (
                fast_load_mode(session, client, scale, password, trace)
                if scale.fast_load
                else nullcontext()
            ):
                for position, group in enumerate(groups, 1):
                    remaining -= len(group)
                    writing = True
                    lines = [
                        line for record in group for line in record.message_changes
                    ]
                    write_descriptions(
                        client,
                        lines,
                        batch=batch,
                        verify=scale.verify_messages,
                        trace=trace,
                    )
                    description_lines_written += len(lines)
                    targets = []
                    for record in group:
                        target = record.target
                        assert target is not None
                        if target == record.previous:
                            written += 1
                            confirmed += 1
                        else:
                            targets.append(target)
                    if not targets:
                        writing = False
                        report_write(position)
                        continue
                    label = "Запись блоками" if batch else "Запись"
                    if scale.verify_plu:
                        label += " и контрольное чтение"
                    with scale_step(
                        trace,
                        label,
                        plu=None if batch else targets[0].number,
                        verbose=not batch,
                    ):
                        options = {} if scale.verify_plu else {"verify": False}
                        entries = upload(targets, **options).entries
                        expected_status = (
                            CatalogEntryStatus.VERIFIED
                            if scale.verify_plu
                            else CatalogEntryStatus.ACKNOWLEDGED
                        )
                        accepted = sum(
                            entry.status is expected_status for entry in entries
                        )
                        written += accepted
                        confirmed += accepted
                        if accepted != len(targets):
                            report_write(position, force=True)
                            raise ScaleError(
                                _report_write_failures(
                                    entries, remaining, trace, expected_status
                                )
                            )
                    writing = False
                    report_write(position)
    except (SDKError, ScaleError) as error:
        write_label = "Записано и сверено" if verify_writes else "Записано"
        progress = (
            f"Выгрузка не завершена. Подтверждено {confirmed} из {total}. "
            f"{write_label}: {written}. "
            if (writing or written) and confirmed < total
            else ""
        )
        if description_lines_written and confirmed < total:
            progress += f"Строк описаний подтверждено в завершённых блоках: {description_lines_written}. "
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
    entries: tuple[CatalogEntryResult, ...],
    not_sent: int,
    trace: Trace | None,
    success: CatalogEntryStatus = CatalogEntryStatus.VERIFIED,
) -> str:
    failures: list[str] = []
    for entry in entries:
        if entry.status is success:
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
