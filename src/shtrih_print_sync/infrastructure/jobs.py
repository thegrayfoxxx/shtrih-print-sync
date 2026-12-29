"""Общие операции для технических команд и окна кассира."""

import asyncio
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from ssl import SSLCertVerificationError
from uuid import UUID

from aiohttp import ClientError
from python_1c_odata import Infobase, ODataError

from ..application import exchange, preparation
from ..application.results import (
    Action,
    Outcome,
    OutcomeStatus,
    PreparationError,
    PreparationResult,
    ScalePlanOutcome,
    ScaleProgress,
    UploadResult,
    catalog_status,
)
from ..application.write_plan import ComparisonError, plan_device
from ..domain.catalog import CatalogResult, CatalogSummary
from ..domain.groups import product_group_paths, products_in_groups, resolve_groups
from ..domain.settings import DEFAULT_SOURCE_ID, Profile, Scale, Settings, Source
from ..domain.values import product_key
from ..presentation.formatting import (
    catalog_notes,
    format_upload,
    profile_price_kind_title,
    profile_source_title,
    profile_title,
    source_diagnostic_label,
    source_label,
    warning_lines,
    warning_overview,
)
from .diagnostics.trace import Trace, error_summary, step
from .odata.client import open_source, read_rows
from .odata.source import read_catalog, read_product_groups
from .scales.client import ScaleError, check_scale
from .scales.preflight import plan_scale
from .scales.upload import upload_scale, upload_scale_batch
from .storage.automation import AutomationStore
from .storage.files import data_dir, operation_lock

type SecretReader = Callable[[str], str]
SOURCE_ERRORS = (ClientError, ODataError, OSError, ValueError)


def source_error_message(
    source: Source, error: Exception, *, source_id: str = DEFAULT_SOURCE_ID
) -> str:
    return f"{source_label(source, source_id)}: {describe_error(error)}"


def source_for_profile(
    settings: Settings, profile: Profile, profile_key: str | None = None
) -> tuple[str, Source]:
    source_id = profile.source_id
    source = settings.sources.get(source_id)
    if source is None:
        profile_note = f" профиля «{profile_key}»" if profile_key else ""
        raise ValueError(f"Не найден источник «{source_id}»{profile_note}.")
    return source_id, source


def unexpected_error(stage: str, error: Exception, trace: Trace | None = None) -> str:
    message = f"{stage}: непредвиденная ошибка ({error_summary(error)})."
    if trace is not None:
        trace.note(message, level="ERROR")
        message += f" Отчёт: {trace.reference}."
    return message + " Обратитесь к администратору."


def describe_error(error: Exception) -> str:
    if isinstance(error, ODataError):
        return f"1С вернула HTTP {error.status}. Проверьте доступ и настройки OData."
    if isinstance(error, TimeoutError):
        return "Истекло время ожидания ответа."
    if isinstance(error, SSLCertVerificationError):
        return (
            "Не удалось проверить сертификат 1С. Проверьте адрес публикации, "
            "срок действия сертификата и доверие к его издателю."
        )
    if isinstance(error, ClientError):
        return "Не удалось получить ответ от 1С."
    if isinstance(error, OSError):
        return "Не удалось открыть файл настроек или установить соединение."
    if isinstance(error, (ValueError, ScaleError)):
        return str(error)
    return unexpected_error("Операция", error)


async def preview_catalog(
    source: Source,
    profile: Profile,
    get_secret: SecretReader,
    *,
    trace: Trace | None = None,
) -> CatalogResult:
    cutoff = datetime.now(UTC)
    async with open_source(source, get_secret) as infobase:
        return await read_catalog(
            infobase,
            profile,
            trace=trace,
            timezone=source.timezone,
            cutoff=cutoff,
        )


async def list_products(
    source: Source,
    entity: str,
    name: str,
    odata_filter: str,
    get_secret: SecretReader,
    *,
    group_ids: tuple[str, ...] = (),
    include_subgroups: bool = False,
    trace: Trace | None = None,
) -> list[tuple[str, str]]:
    async with open_source(source, get_secret) as infobase:
        with step(trace, "Чтение списка для выбора товаров"):
            fields = ["Ref_Key", name]
            allowed_groups = None
            if group_ids:
                groups = await read_product_groups(infobase, entity, name)
                allowed_groups = resolve_groups(groups, group_ids, include_subgroups)
                fields.extend(("Parent_Key", "IsFolder"))
                odata_filter = f"({odata_filter}) and (IsFolder eq false)"
            rows = await read_rows(infobase, entity, fields, odata_filter)
            if allowed_groups is not None:
                rows = products_in_groups(rows, allowed_groups)
    return sorted(
        ((str(UUID(product_key(row["Ref_Key"]))), str(row[name])) for row in rows),
        key=lambda item: (item[1].casefold(), item[0]),
    )


async def list_product_groups(
    source: Source,
    entity: str,
    name: str,
    get_secret: SecretReader,
    *,
    trace: Trace | None = None,
) -> list[tuple[str, str]]:
    async with open_source(source, get_secret) as infobase:
        with step(trace, "Чтение групп товаров"):
            groups = await read_product_groups(infobase, entity, name)
    return sorted(
        product_group_paths(groups).items(),
        key=lambda item: (item[1].casefold(), item[0]),
    )


async def prepare_profiles(
    settings: Settings,
    keys: Iterable[str],
    get_secret: SecretReader,
    *,
    trace: Trace | None = None,
) -> dict[str, PreparationResult]:
    def missing(message: str) -> None:
        if trace is not None:
            trace.note(f"Подготовка ассортимента: {message}", level="ERROR")

    async def read(
        session: Infobase, key: str, profile: Profile, source: Source, cutoff: datetime
    ) -> CatalogResult:
        diagnostic = source_diagnostic_label(source, profile.source_id)
        with step(trace, f"Чтение ассортимента «{key}» (источник {diagnostic})"):
            return await read_catalog(
                session, profile, trace=trace, timezone=source.timezone, cutoff=cutoff
            )

    def describe(
        source: Source, source_id: str, key: str | None, error: Exception
    ) -> str:
        diagnostic = source_diagnostic_label(source, source_id)
        if not isinstance(error, SOURCE_ERRORS):
            stage = "Сеанс 1С" if key is None else "Чтение ассортимента"
            return unexpected_error(f"{stage} ({diagnostic})", error, trace)
        if trace is not None:
            stage = (
                f"Сеанс источника {diagnostic}"
                if key is None
                else f"Профиль «{key}» (источник {diagnostic})"
            )
            trace.note(f"{stage}: {error_summary(error)}.", level="ERROR")
        return source_error_message(source, error, source_id=source_id)

    return await preparation.prepare_profiles(
        settings,
        keys,
        cutoff=datetime.now(UTC),
        connect=lambda source: open_source(source, get_secret),
        read=read,
        describe=describe,
        missing=missing,
    )


async def prepare_upload(
    settings: Settings,
    keys: Iterable[str],
    get_secret: SecretReader,
    *,
    trace: Trace | None = None,
) -> dict[str, PreparationResult]:
    profiles = [settings.scales[key].profile for key in keys]
    try:
        with step(trace, "Подготовка ассортимента из 1С"):
            return await prepare_profiles(settings, profiles, get_secret, trace=trace)
    except SOURCE_ERRORS as error:
        message = describe_error(error)
    except Exception as error:
        message = unexpected_error("Подготовка выгрузки", error, trace)
    return {
        key: PreparationError(
            "prepare",
            settings.profiles[key].source_id if key in settings.profiles else "",
            key,
            message,
        )
        for key in profiles
    }


def _prepare_catalogs(
    settings: Settings,
    keys: list[str],
    get_secret: SecretReader,
    report: Callable[[str], None],
    directory: Path,
    title: str,
) -> dict[str, PreparationResult]:
    report("Чтение товаров и цен из 1С…")
    with Trace(title, directory) as trace:
        return asyncio.run(prepare_upload(settings, keys, get_secret, trace=trace))


def plan_scales(
    settings: Settings,
    keys: list[str],
    get_secret: SecretReader,
    *,
    on_progress: Callable[[str], None] | None = None,
    diagnostics_directory: Path | None = None,
) -> list[ScalePlanOutcome]:
    if not keys:
        return []
    directory = (
        diagnostics_directory if diagnostics_directory is not None else data_dir()
    )
    report = on_progress or (lambda _message: None)
    outcomes: list[ScalePlanOutcome] = []
    with operation_lock("exchange"):
        catalogs = _prepare_catalogs(
            settings, keys, get_secret, report, directory, "Подготовка плана записи"
        )
        for key in keys:
            scale = settings.scales[key]
            plan = ScalePlanOutcome(
                key,
                scale.name,
                source_title=profile_source_title(settings, scale.profile),
                assortment_title=profile_title(settings, scale.profile),
                price_kind_title=profile_price_kind_title(settings, scale.profile),
            )
            catalog = catalogs.get(scale.profile)
            outcomes.append(
                _plan_device(plan, scale, catalog, get_secret, directory, report)
            )
    return outcomes


def _plan_device(
    plan: ScalePlanOutcome,
    scale: Scale,
    catalog: PreparationResult | None,
    get_secret: SecretReader,
    directory: Path,
    report: Callable[[str], None],
) -> ScalePlanOutcome:
    def compare(ready: CatalogResult):
        with Trace("План записи", directory, transport=scale.transport.value) as trace:
            try:
                return plan_scale(
                    scale,
                    get_secret(scale.password_env),
                    ready.products,
                    trace=trace,
                    on_progress=lambda message: report(f"{scale.name}: {message}"),
                )
            except (OSError, ValueError, ScaleError) as error:
                return ComparisonError(describe_error(error))
            except Exception as error:
                return ComparisonError(unexpected_error("План записи", error, trace))

    return plan_device(plan, catalog, compare)


def run_scales(
    settings: Settings,
    keys: list[str],
    action: Action,
    get_secret: SecretReader,
    on_progress: Callable[[str], None],
    on_result: Callable[[Outcome], None],
    *,
    prepared: dict[str, PreparationResult] | None = None,
    diagnostics_directory: Path | None = None,
    on_scale_progress: Callable[[ScaleProgress], None] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    on_warning: Callable[[str, str], None] | None = None,
    before_upload: Callable[[str], None] | None = None,
) -> None:
    if action not in ("check", "sync"):
        raise ValueError("Неизвестная операция с весами.")
    directory = (
        diagnostics_directory if diagnostics_directory is not None else data_dir()
    )
    with operation_lock("exchange"):
        catalogs: dict[str, PreparationResult]
        if action == "check":
            catalogs = {}
        elif prepared is not None:
            catalogs = prepared
        else:
            catalogs = _prepare_catalogs(
                settings,
                keys,
                get_secret,
                on_progress,
                directory,
                "Подготовка выгрузки",
            )
        exchange.run_scales(
            settings,
            keys,
            action,
            catalogs,
            operate=lambda key, scale, catalog, progress: _run_scale(
                key,
                scale,
                action,
                get_secret,
                catalog,
                directory,
                progress,
                on_warning,
                before_upload,
            ),
            on_progress=on_progress,
            on_result=on_result,
            on_scale_progress=on_scale_progress,
            stop_requested=stop_requested,
        )


def _check_connection(
    scale: Scale,
    get_secret: SecretReader,
    trace: Trace,
    progress: exchange.Progress | None,
) -> str:
    if progress is not None:
        progress("Подключение к весам…")
    capacity = check_scale(scale, get_secret(scale.password_env), trace=trace)
    trace.note(f"Вместимость: {capacity} ПЛУ.")
    return f"На связи, вместимость — {capacity} ПЛУ."


def _ready_catalog(catalog: PreparationResult | None) -> CatalogResult:
    if catalog is None:
        raise ValueError("Ассортимент не подготовлен.")
    if isinstance(catalog, PreparationError):
        raise ValueError(catalog.message)
    return catalog


def _log_upload(trace: Trace, summary: CatalogSummary, scale: Scale, mode: str) -> None:
    if overview := warning_overview(summary):
        trace.note(overview, level="WARNING")
    if summary.skipped:
        trace.note(f"Пропущено товаров: {len(summary.skipped)}.", level="WARNING")
    if summary.excluded:
        trace.note(f"Исключено вручную товаров: {len(summary.excluded)}.")
    if summary.inactive_exclusions:
        trace.note(f"Исключений вне текущего отбора: {summary.inactive_exclusions}.")
    trace.note(f"Режим выгрузки: {mode}.")
    lookup_scope = "выключен"
    if scale.verify_item_code:
        lookup_scope = "для пустых ПЛУ" if scale.lookup_new_plu_only else "для всех ПЛУ"
    trace.note(
        f"Поиск по коду: {lookup_scope}. Таймаут ответа: {scale.timeout:g} с.",
        level="DEBUG",
    )


def _upload_catalog(
    scale: Scale,
    password: str,
    catalog: CatalogResult,
    trace: Trace,
    progress: exchange.Progress | None,
) -> UploadResult:
    upload = upload_scale_batch if scale.batch_upload else upload_scale
    if progress is None:
        return upload(scale, password, catalog.products, trace=trace)
    return upload(scale, password, catalog.products, trace=trace, on_progress=progress)


def _with_catalog_notes(
    message: str,
    summary: CatalogSummary | None,
    name: str,
    on_warning: Callable[[str, str], None] | None,
) -> str:
    if summary is None:
        return message
    if notes := catalog_notes(summary, include_warnings=on_warning is None):
        message += "\n\n" + notes
    if on_warning is not None:
        for warning in warning_lines(summary):
            on_warning(name, warning)
    return message


def _run_scale(
    key: str,
    scale: Scale,
    action: Action,
    get_secret: SecretReader,
    catalog: PreparationResult | None,
    directory: Path,
    progress: exchange.Progress | None,
    on_warning: Callable[[str, str], None] | None,
    before_upload: Callable[[str], None] | None,
) -> Outcome:
    title = "Проверка связи" if action == "check" else "Выгрузка на весы"
    status = OutcomeStatus.SUCCESS
    summary = None
    tracked = False
    upload_returned = False
    with Trace(title, directory, transport=scale.transport.value) as trace:
        trace.note(
            f"Порт весов: {scale.port}. Локальный порт: {scale.local_port or 'авто'}."
        )
        try:
            with trace.step(title):
                if action == "check":
                    message = _check_connection(scale, get_secret, trace, progress)
                else:
                    catalog = _ready_catalog(catalog)
                    summary = catalog.summary
                    mode = "пакетный" if scale.batch_upload else "последовательный"
                    _log_upload(trace, summary, scale, mode)
                    automation = AutomationStore(data_dir())
                    device = automation.manual_start(scale)
                    if before_upload is not None:
                        before_upload(key)
                        tracked = True
                    result = _upload_catalog(
                        scale, get_secret(scale.password_env), catalog, trace, progress
                    )
                    upload_returned = True
                    if device is not None and result.confirmed == len(catalog.products):
                        automation.manual_success(device, scale, catalog)
                    message = format_upload(
                        result,
                        mode,
                        verify_plu=scale.verify_plu,
                        verify_descriptions=not scale.upload_descriptions
                        or scale.verify_messages,
                    )
                    trace.note(message)
                    status = catalog_status(catalog)
        except (OSError, ValueError, ScaleError) as error:
            if tracked and upload_returned:
                # Ошибка оформления уже полученного ответа не является отказом весов.
                raise
            status, message = OutcomeStatus.ERROR, describe_error(error)
        except Exception as error:
            if tracked:
                # Ошибка после начала обмена: сохранить маркер до ручной сверки.
                raise
            status, message = OutcomeStatus.ERROR, unexpected_error(title, error, trace)
    message = _with_catalog_notes(message, summary, scale.name, on_warning)
    return Outcome(key, scale.name, status, message, trace.reference)
