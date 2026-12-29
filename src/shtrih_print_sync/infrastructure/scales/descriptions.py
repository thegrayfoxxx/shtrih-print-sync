"""Подготовка, сверка и запись строк описаний."""

from collections.abc import Callable
from dataclasses import replace
from textwrap import wrap

from shtrih_print_sdk import (
    CatalogEntryStatus,
    DeviceError,
    MessageLine,
    ScaleClient,
)
from shtrih_print_sdk import ScaleError as SDKError

from ...domain.catalog import Product
from ..diagnostics.trace import Trace
from .client import PluConflict, ScaleError, ScaleReader, describe_sdk_error, scale_step
from .records import CheckedRecord
from .statistics import WriteLog, expected_status, record_replies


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


def check_descriptions(
    reader: ScaleReader,
    products: list[Product],
    checked: list[CheckedRecord],
    *,
    report: Callable[[str], None],
) -> None:
    read = reader.read

    def read_line(plu: int, number: int) -> MessageLine:
        return read(
            "Чтение строки описания",
            lambda device: device.read_message_line(plu, number),
            plu=plu,
        )

    candidates = [
        (index, product, record)
        for index, (product, record) in enumerate(zip(products, checked, strict=True))
        if record.target is not None
        and product.description is not None
        and (product.description.strip() or record.target.message_number == product.plu)
    ]
    if not candidates:
        return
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
        and record.previous.message_number not in (0, record.previous.number)
    }
    for index, product, record in candidates:
        assert product.description is not None
        try:
            checked[index] = check_description(
                record,
                description=product.description,
                message_capacity=message_capacity,
                line_count=line_count,
                shared_numbers=shared_numbers,
                read_line=read_line,
            )
        except PluConflict as error:
            if not reader.collect_conflicts:
                raise
            checked[index] = CheckedRecord(record.previous, None, str(error))
            if reader.trace:
                reader.trace.note(str(error), plu=product.plu, level="WARNING")


def write_descriptions(
    client: ScaleClient,
    lines: list[MessageLine],
    *,
    batch: bool,
    verify: bool,
    trace: Trace | None,
    log: WriteLog | None = None,
) -> None:
    if not lines:
        return
    if log is None:
        log = WriteLog()
    label = "Запись и сверка описаний" if verify else "Запись описаний"
    with scale_step(
        trace,
        f"{label} блоками" if batch else label,
        plu=None if batch else lines[0].message_number,
    ):
        if batch:
            options = {} if verify else {"verify": False}
            keys = [(line.message_number, line.line_number) for line in lines]
            log.lines.update(dict.fromkeys(keys, CatalogEntryStatus.UNKNOWN))
            result = client.upload_messages(lines, **options)
            record_replies(
                log.lines,
                keys,
                (
                    ((entry.message_number, entry.line_number), entry.status)
                    for entry in result.entries
                ),
                "строк описания",
            )
            expected = expected_status(verify=verify)
            accepted = sum(entry.status is expected for entry in result.entries)
            for entry in result.entries:
                if entry.status is not expected:
                    detail = (
                        f" ({describe_sdk_error(entry.error)})" if entry.error else ""
                    )
                    raise ScaleError(
                        f"ПЛУ {entry.message_number}: не подтверждена строка описания "
                        f"{entry.line_number}{detail}. "
                        f"Строк описаний {'сверено' if verify else 'принято'}: {accepted} из {len(lines)}."
                    )
        else:
            for accepted, line in enumerate(lines):
                key = (line.message_number, line.line_number)
                log.lines[key] = CatalogEntryStatus.UNKNOWN
                try:
                    client.write_message_line(line)
                    log.lines[key] = CatalogEntryStatus.ACKNOWLEDGED
                    if not verify:
                        continue
                    if (
                        client.read_message_line(line.message_number, line.line_number)
                        == line
                    ):
                        log.lines[key] = CatalogEntryStatus.VERIFIED
                        continue
                except SDKError as error:
                    if (
                        isinstance(error, DeviceError)
                        and log.lines[key] is CatalogEntryStatus.UNKNOWN
                    ):
                        log.lines[key] = CatalogEntryStatus.REJECTED
                    detail = describe_sdk_error(error)
                    cause = error
                else:
                    log.lines[key] = CatalogEntryStatus.VERIFICATION_FAILED
                    detail = "данные не совпали после записи"
                    cause = None
                raise ScaleError(
                    f"Строка описания {line.line_number}: {detail}. "
                    f"Строк описания {'сверено' if verify else 'принято'}: {accepted} из {len(lines)}."
                ) from cause
