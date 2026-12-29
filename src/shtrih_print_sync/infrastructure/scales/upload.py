"""Отправка проверенных изменений и отчёт о ходе выгрузки."""

from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from functools import partial
from time import monotonic

from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    ScaleClient,
)
from shtrih_print_sdk import ScaleError as SDKError

from ...application.results import UploadResult
from ...domain.catalog import Product, validate_catalog
from ...domain.settings import Scale
from ...presentation.formatting import upload_summary
from ..diagnostics.trace import Trace, error_summary, step
from . import client as connection
from .client import (
    OpenScale,
    ScaleError,
    describe_sdk_error,
    fast_load_mode,
    scale_step,
)
from .descriptions import write_descriptions
from .preflight import open_checked_scale
from .records import CheckedRecord
from .statistics import WriteLog, expected_status, record_replies


class UploadError(ScaleError):
    def __init__(self, message: str, result: UploadResult) -> None:
        super().__init__(message)
        self.result = result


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


def _write_group(
    client: ScaleClient,
    group: list[CheckedRecord],
    scale: Scale,
    *,
    batch: bool,
    trace: Trace | None,
    log: WriteLog,
) -> None:
    lines = [line for record in group for line in record.message_changes]
    write_descriptions(
        client,
        lines,
        batch=batch,
        verify=scale.verify_messages,
        trace=trace,
        log=log,
    )
    targets = []
    for record in group:
        target = record.target
        assert target is not None
        if target != record.previous:
            targets.append(target)
    if not targets:
        return
    upload = client.upload_catalog_blocks if batch else client.upload_catalog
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
        numbers = [target.number for target in targets]
        log.plu.update(dict.fromkeys(numbers, CatalogEntryStatus.UNKNOWN))
        entries = upload(targets, **options).entries
        record_replies(
            log.plu,
            numbers,
            ((entry.plu_number, entry.status) for entry in entries),
            "ПЛУ",
        )
        expected = expected_status(verify=scale.verify_plu)
        if any(entry.status is not expected for entry in entries):
            raise ScaleError(_report_write_failures(entries, trace, expected))


def _send_changes(
    session: ExitStack,
    client: ScaleClient,
    scale: Scale,
    password: str,
    changes: list[CheckedRecord],
    *,
    total: int,
    opener: OpenScale,
    log: WriteLog,
    trace: Trace | None,
    report: Callable[[str], None],
    batch: bool,
) -> None:
    matched = total - len(changes)
    plu_changes = sum(record.target != record.previous for record in changes)
    has_descriptions = any(record.message_changes for record in changes)
    verify_writes = (not plu_changes or scale.verify_plu) and (
        not has_descriptions or scale.verify_messages
    )
    groups = (changes,) if batch else ([record] for record in changes)
    if has_descriptions or not scale.verify_plu:
        report(f"Обновление товаров на весах: {len(changes)}…")
    elif batch:
        report(f"Запись блока изменённых ПЛУ: {len(changes)} и контрольное чтение…")
    else:
        report(f"Запись и проверка изменённых ПЛУ: {len(changes)}…")
    progress_step = max(1, len(changes) // 10)
    last_report = monotonic()

    done = 0

    def report_write(count: int) -> None:
        nonlocal last_report, done
        done += count
        now = monotonic()
        if (
            done == 1
            or done == len(changes)
            or done % progress_step == 0
            or now - last_report >= 0.5
        ):
            action = (
                "Запись и проверка: подтверждено"
                if verify_writes
                else "Выгрузка: обработано"
            )
            report(f"{action} {matched + done} из {total}.")
            last_report = now

    with (
        fast_load_mode(session, client, scale, password, trace, opener=opener)
        if scale.fast_load
        else nullcontext()
    ):
        for group in groups:
            _write_group(client, group, scale, batch=batch, trace=trace, log=log)
            report_write(len(group))


def upload_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    opener: OpenScale | None = None,
    trace: Trace | None = None,
    batch: bool = False,
    on_progress: Callable[[str], None] | None = None,
    before_write: Callable[[list[CheckedRecord]], None] | None = None,
) -> UploadResult:
    report = on_progress or (lambda _message: None)
    with step(trace, "Подготовка записей весов"):
        products = validate_catalog(products)
    total = len(products)
    log = WriteLog()
    checked: list[CheckedRecord] = []
    try:
        with ExitStack() as session:
            client, checked = open_checked_scale(
                session,
                scale,
                password,
                products,
                trace,
                opener=opener or connection.open_scale,
                on_progress=on_progress,
            )
            if before_write is not None:
                before_write(checked)
            changes = [
                record
                for record in checked
                if record.target != record.previous or record.message_changes
            ]
            if not changes:
                report(f"Изменений нет: совпало {total} из {total}.")
                return UploadResult(total, 0)
            _send_changes(
                session,
                client,
                scale,
                password,
                changes,
                total=total,
                opener=opener or connection.open_scale,
                log=log,
                trace=trace,
                report=report,
                batch=batch,
            )
    except (SDKError, ScaleError, OSError) as error:
        result = log.result(checked) if checked else UploadResult(0, 0, not_sent=total)
        progress = f"Выгрузка не завершена. Подтверждено {result.confirmed} из {total}.\n{upload_summary(result)}"
        message = (
            f"Открытие канала: {describe_sdk_error(error)}"
            if isinstance(error, SDKError)
            else "Ошибка соединения с весами."
            if isinstance(error, OSError)
            else str(error)
        )
        report(progress)
        if trace:
            trace.note(progress, level="ERROR")
        raise UploadError(f"{progress}\n{message}", result) from error
    return log.result(checked)


def _report_write_failures(
    entries: tuple[CatalogEntryResult, ...],
    trace: Trace | None,
    success: CatalogEntryStatus = CatalogEntryStatus.VERIFIED,
) -> str:
    failures: list[str] = []
    for entry in entries:
        if entry.status is success:
            continue
        failures.append(write_failure(entry))
        if entry.status in (CatalogEntryStatus.NOT_SENT, CatalogEntryStatus.SKIPPED):
            if entry.error is None:
                continue
        if trace:
            detail = f" ({error_summary(entry.error)})" if entry.error else ""
            trace.note(
                f"Результат записи: {entry.status.name}{detail}.",
                plu=entry.plu_number,
                level="ERROR",
            )
    return "\n".join(failures)


upload_scale_batch = partial(upload_scale, batch=True)
