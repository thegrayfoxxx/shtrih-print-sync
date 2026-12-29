"""Команды, ошибки и восстановление соединения с весами."""

import os
from collections.abc import Callable, Generator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    suppress,
)
from functools import partial

from shtrih_print_sdk import (
    DeviceError,
    DriverConfig,
    DriverError,
    ExtendedPlu,
    ResponseTimeoutError,
    ScaleClient,
    UdpConfig,
)
from shtrih_print_sdk import ScaleError as SDKError

from ...domain.settings import Scale, ScaleTransport
from ...domain.values import bounded_integer
from ..diagnostics.trace import Trace, error_summary, step

type OpenScale = Callable[[Scale, str], AbstractContextManager[ScaleClient]]

READ_PLU_ABSENT = (139, 140)
FIND_ITEM_CODE_ABSENT = (139, 156)


class ScaleError(Exception):
    """Ошибка проверки или выгрузки на весы."""


class PluConflict(ScaleError):
    """Запись конкретного ПЛУ заблокирована проверкой."""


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
        return f"Ошибка DrvLP ({error_summary(error)})."
    if isinstance(error, DeviceError):
        return f"Весы вернули код {error.code}."
    return f"Ошибка обмена с весами ({error_summary(error)})."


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


def check_scale(
    scale: Scale,
    password: str,
    *,
    opener: OpenScale | None = None,
    trace: Trace | None = None,
) -> int:
    try:
        with (
            (opener or open_scale)(scale, password) as client,
            scale_step(trace, "Чтение вместимости ПЛУ"),
        ):
            return bounded_integer(
                client.read_plu_capacity(), "Вместимость весов", 65535
            )
    except SDKError as error:
        raise ScaleError(f"Открытие канала: {describe_sdk_error(error)}") from error


def diagnose_scale(
    scale: Scale,
    password: str,
    plu: int,
    *,
    opener: OpenScale | None = None,
    trace: Trace | None = None,
) -> str:
    plu = bounded_integer(plu, "ПЛУ", 65535)
    lines: list[str] = []
    try:
        with (opener or open_scale)(scale, password) as client:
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
                if isinstance(cause, DeviceError) and cause.code in READ_PLU_ABSENT:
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
        if error.code in READ_PLU_ABSENT:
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
        if error.code not in FIND_ITEM_CODE_ABSENT:
            raise
    else:
        if assigned != record.number:
            raise PluConflict(
                f"Код товара {record.item_code} уже используется в ПЛУ {assigned}."
            )


class ScaleReader:
    """Сверка всегда продолжает работу на последнем открытом клиенте."""

    def __init__(
        self,
        session: ExitStack,
        scale: Scale,
        password: str,
        *,
        trace: Trace | None,
        collect_conflicts: bool,
        opener: OpenScale,
    ):
        self._session = session
        self._connect = partial(opener, scale, password)
        self.trace = trace
        self.collect_conflicts = collect_conflicts
        self.client = session.enter_context(self._connect())
        self._retries = (
            scale.udp_read_retries if scale.transport is ScaleTransport.UDP else 0
        )

    def read[T](
        self,
        label: str,
        operation: Callable[[ScaleClient], T],
        *,
        plu: int | None = None,
    ) -> T:
        trace = self.trace
        retries = self._retries
        attempt = 0

        def read_error_level(error: Exception) -> str:
            if self.collect_conflicts and isinstance(error, PluConflict):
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
                    return operation(self.client)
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
                self._session.close()
                self.client = self._session.enter_context(self._connect())


@contextmanager
def fast_load_mode(
    session: ExitStack,
    client: ScaleClient,
    scale: Scale,
    password: str,
    trace: Trace | None,
    *,
    opener: OpenScale | None = None,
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
                    recovery = session.enter_context(
                        (opener or open_scale)(scale, password)
                    )
                    recovery.set_fast_load(False)
            except (OSError, ScaleError) as error:
                message = (
                    "Не удалось подтвердить выключение режима быстрой загрузки. "
                    "Если режим ещё активен, нажмите «Отмена» на весах."
                )
                if isinstance(failure, Exception):
                    detail = (
                        str(failure)
                        if isinstance(failure, ScaleError)
                        else error_summary(failure)
                    )
                    raise ScaleError(f"{detail}\n{message}") from failure
                if failure is not None:
                    failure.add_note(message)
                else:
                    raise ScaleError(f"Данные записаны. {message}") from error
