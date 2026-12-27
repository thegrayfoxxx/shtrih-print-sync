"""Общие операции для технических команд и окна кассира."""

import asyncio
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import UUID

from aiohttp import ClientError
from filelock import FileLock
from python_1c_odata import Infobase, ODataError

from .catalog import CatalogIssue, CatalogResult
from .config import DEFAULT_SOURCE_ID, Profile, Settings, Source
from .diagnostics import Trace, step
from .odata import (
    product_group_paths,
    product_key,
    products_in_groups,
    read_catalog,
    read_product_groups,
    read_rows,
    resolve_groups,
)
from .scale import (
    ScaleError,
    WritePlanEntry,
    check_scale,
    plan_scale,
    upload_scale,
    upload_scale_batch,
)

type SecretReader = Callable[[str], str]
type Action = Literal["check", "sync"]
type HistoryAction = Literal["check", "sync", "prepare"]

SOURCE_ERRORS = (ClientError, ODataError, KeyError, OSError, ValueError)
UNPROCESSED_MESSAGE = "Не обработано: выгрузка остановлена по запросу кассира."


@dataclass(frozen=True)
class Outcome:
    key: str
    name: str
    ok: bool
    message: str
    diagnostics: str = ""
    partial: bool = False
    unprocessed: bool = False


@dataclass(frozen=True)
class ScaleProgress:
    key: str
    message: str
    index: int
    total: int


@dataclass(frozen=True)
class ScalePlanOutcome:
    key: str
    name: str
    entries: tuple[WritePlanEntry, ...] = ()
    skipped: tuple[str, ...] = ()
    error: str = ""
    source_title: str = ""
    assortment_title: str = ""
    price_kind_title: str = ""
    excluded: tuple[str, ...] = ()
    inactive_exclusions: int = 0
    issues: tuple[CatalogIssue, ...] = ()
    price_periods: tuple[tuple[int, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.error and all(
            entry.status != "conflict" for entry in self.entries
        )


def data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (
        Path(local) if local else Path.home() / ".local" / "share"
    ) / "shtrih-print-sync"


def operation_lock(name: str) -> FileLock:
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return FileLock(directory / f"{name}.lock", timeout=0)


def open_source(source: Source, get_secret: SecretReader) -> Infobase:
    return Infobase(
        source.server,
        source.publication,
        get_secret(source.username_env),
        get_secret(source.password_env),
        timeout=20,
    )


def source_label(source: Source, source_id: str = DEFAULT_SOURCE_ID) -> str:
    """Безопасное имя источника для сообщений: без адреса публикации и секретов."""
    if source.title and (title := source.title.strip()):
        return title
    if source_id != DEFAULT_SOURCE_ID:
        return source_id
    return "1С"


def source_diagnostic_label(source: Source, source_id: str) -> str:
    return f"{source_id} ({source_label(source, source_id)})"


def source_error_message(
    source: Source, error: Exception, *, source_id: str = DEFAULT_SOURCE_ID
) -> str:
    return f"{source_label(source, source_id)}: {describe_error(error)}"


def profile_title(settings: Settings, profile_key: str) -> str:
    profile = settings.profiles.get(profile_key)
    title = profile.title if profile is not None else None
    if isinstance(title, str) and (title := title.strip()):
        return title
    return profile_key


def profile_source_title(settings: Settings, profile_key: str) -> str:
    profile = settings.profiles.get(profile_key)
    if profile is None:
        return "1С"
    source_id = profile.source_id
    source = settings.sources.get(source_id)
    if source is not None:
        return source_label(source, source_id)
    return source_id if source_id != DEFAULT_SOURCE_ID else "1С"


def _display_price_kind_title(value: str) -> str:
    title = value.strip()
    if not title:
        return ""
    try:
        UUID(title)
    except ValueError:
        return title
    return ""


def profile_price_kind_title(settings: Settings, profile_key: str) -> str:
    profile = settings.profiles.get(profile_key)
    if profile is None or not isinstance(profile.price_kind_title, str):
        return ""
    return _display_price_kind_title(profile.price_kind_title)


def source_for_profile(
    settings: Settings, profile: Profile, profile_key: str | None = None
) -> tuple[str, Source]:
    source_id = profile.source_id
    source = settings.sources.get(source_id)
    if source is None:
        profile_note = f" профиля «{profile_key}»" if profile_key else ""
        raise ValueError(f"Не найден источник «{source_id}»{profile_note}.")
    return source_id, source


def describe_error(error: Exception) -> str:
    if isinstance(error, ODataError):
        return f"1С вернула HTTP {error.status}. Проверьте доступ и настройки OData."
    if isinstance(error, KeyError):
        return "Нужный набор отсутствует в метаданных OData."
    if isinstance(error, TimeoutError):
        return "Истекло время ожидания ответа."
    if isinstance(error, ClientError):
        return "Не удалось получить ответ от 1С."
    if isinstance(error, OSError):
        return "Не удалось открыть файл настроек или установить соединение."
    return str(error)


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
) -> dict[str, CatalogResult | str]:
    profiles = list(dict.fromkeys(keys))
    cutoff = datetime.now(UTC)
    grouped: dict[str, list[str]] = {}
    for key in profiles:
        source_id = settings.profiles[key].source_id
        grouped.setdefault(source_id, []).append(key)

    catalogs: dict[str, CatalogResult | str] = {}
    for source_id, profile_keys in grouped.items():
        source = settings.sources.get(source_id)
        if source is None:
            message = f"Не найден источник «{source_id}»."
            if trace is not None:
                trace.note(f"Подготовка ассортимента: {message}", level="ERROR")
            for key in profile_keys:
                catalogs[key] = message
            continue
        diagnostic = source_diagnostic_label(source, source_id)
        try:
            async with open_source(source, get_secret) as infobase:
                for key in profile_keys:
                    try:
                        with step(
                            trace,
                            f"Чтение ассортимента «{key}» (источник {diagnostic})",
                        ):
                            catalogs[key] = await read_catalog(
                                infobase,
                                settings.profiles[key],
                                trace=trace,
                                timezone=source.timezone,
                                cutoff=cutoff,
                            )
                    except SOURCE_ERRORS as error:
                        catalogs[key] = source_error_message(
                            source, error, source_id=source_id
                        )
                        if trace is not None:
                            trace.note(
                                f"Профиль «{key}» (источник {diagnostic}): "
                                f"{describe_error(error)}.",
                                level="ERROR",
                            )
        except SOURCE_ERRORS as error:
            message = source_error_message(source, error, source_id=source_id)
            if trace is not None:
                trace.note(
                    f"Сеанс источника {diagnostic}: {describe_error(error)}.",
                    level="ERROR",
                )
            for key in profile_keys:
                catalogs.setdefault(key, message)
    return {key: catalogs[key] for key in profiles}


async def prepare_upload(
    settings: Settings,
    keys: Iterable[str],
    get_secret: SecretReader,
    *,
    trace: Trace | None = None,
) -> dict[str, CatalogResult | str]:
    profiles = [settings.scales[key].profile for key in keys]
    try:
        with step(trace, "Подготовка ассортимента из 1С"):
            return await prepare_profiles(settings, profiles, get_secret, trace=trace)
    except SOURCE_ERRORS as error:
        return dict.fromkeys(profiles, describe_error(error))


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
        report("Чтение товаров и цен из 1С…")
        with Trace("Подготовка плана записи", directory) as trace:
            catalogs = asyncio.run(
                prepare_upload(settings, keys, get_secret, trace=trace)
            )
        for key in keys:
            scale = settings.scales[key]
            source_title = profile_source_title(settings, scale.profile)
            assortment_title = profile_title(settings, scale.profile)
            price_kind_title = profile_price_kind_title(settings, scale.profile)
            catalog = catalogs[scale.profile]
            if isinstance(catalog, str):
                outcomes.append(
                    ScalePlanOutcome(
                        key,
                        scale.name,
                        error=f"1С: {catalog}",
                        source_title=source_title,
                        assortment_title=assortment_title,
                        price_kind_title=price_kind_title,
                    )
                )
                continue
            with Trace(
                "План записи", directory, transport=scale.transport.value
            ) as trace:
                try:
                    entries = plan_scale(
                        scale,
                        get_secret(scale.password_env),
                        catalog.products,
                        trace=trace,
                        on_progress=lambda message, name=scale.name: report(
                            f"{name}: {message}"
                        ),
                    )
                except (OSError, ValueError, ScaleError) as error:
                    result = ScalePlanOutcome(
                        key,
                        scale.name,
                        error=describe_error(error),
                        source_title=source_title,
                        assortment_title=assortment_title,
                        price_kind_title=price_kind_title,
                    )
                else:
                    result = ScalePlanOutcome(
                        key,
                        scale.name,
                        entries,
                        tuple(catalog.skipped),
                        source_title=source_title,
                        assortment_title=assortment_title,
                        price_kind_title=price_kind_title,
                        excluded=catalog.excluded,
                        inactive_exclusions=catalog.inactive_exclusions,
                        issues=catalog.issues,
                        price_periods=catalog.price_periods,
                    )
            outcomes.append(result)
    return outcomes


def warning_messages(issues: Iterable[CatalogIssue]) -> list[str]:
    return [issue.message() for issue in issues if issue.action == "warning"]


def format_write_plan(
    outcome: ScalePlanOutcome, *, include_warnings: bool = True
) -> str:
    heading = f"{outcome.name} — план записи без изменения весов"
    price_kind_title = _display_price_kind_title(outcome.price_kind_title)
    context = " · ".join(
        part
        for part in (
            f"Источник 1С: {outcome.source_title.strip()}"
            if outcome.source_title.strip()
            else "",
            f"Ассортимент: {outcome.assortment_title.strip()}"
            if outcome.assortment_title.strip()
            else "",
            f"Вид цены: {price_kind_title}" if price_kind_title else "",
        )
        if part
    )
    if outcome.error:
        lines = [heading]
        if context:
            lines.append(context)
        lines.append(f"План не построен: {outcome.error}")
        return "\n".join(lines)

    titles = {
        "new": "Новые",
        "changed": "Изменятся",
        "unchanged": "Совпадают",
        "conflict": "Конфликты",
    }
    sections: dict[str, list[str]] = {status: [] for status in titles}
    price_periods = dict(outcome.price_periods)
    for entry in outcome.entries:
        product = entry.product
        line = f"ПЛУ {product.plu} · код {product.code} · {product.name}"
        if entry.status != "conflict":
            price = _plan_price(product.price_kopecks)
            if (
                entry.previous_price is not None
                and entry.previous_price != product.price_kopecks
            ):
                price = f"{_plan_price(entry.previous_price)} → {price}"
            line += f" · {price} ₽/кг"
            if period := price_periods.get(product.plu):
                line += f" · цена действует с {period}"
        if entry.reason:
            line += f" · {entry.reason}"
        sections[entry.status].append(line)

    totals = " · ".join(
        f"{title}: {len(sections[status])}" for status, title in titles.items()
    )
    exclusion_totals = ""
    if outcome.excluded:
        exclusion_totals += f" · Исключено вручную: {len(outcome.excluded)}"
    if outcome.inactive_exclusions:
        exclusion_totals += (
            f" · Исключений вне текущего отбора: {outcome.inactive_exclusions}"
        )
    lines = [heading]
    if context:
        lines.append(context)
    lines.append(
        totals + f" · Пропущено по правилам: {len(outcome.skipped)}" + exclusion_totals
    )
    if any(entry.product.price_kopecks == 0 for entry in outcome.entries):
        lines.append("При нулевой стоимости товара обычная этикетка не печатается.")
    if sections["conflict"]:
        lines.append(
            "Сначала устраните конфликты: обычная выгрузка на эти весы остановится до записи."
        )
    if outcome.skipped:
        lines.extend(
            (
                "",
                "Пропущенные товары (прежние записи остаются):",
                *(
                    [
                        issue.message()
                        for issue in outcome.issues
                        if issue.action == "skip"
                    ]
                    or outcome.skipped
                ),
            )
        )
    if include_warnings and (warnings := warning_messages(outcome.issues)):
        lines.extend(("", "Замечания к данным 1С:", *warnings))
    if outcome.excluded:
        lines.extend(
            (
                "",
                "Исключённые вручную товары (не отправляются на весы):",
                *outcome.excluded,
            )
        )
    if outcome.inactive_exclusions:
        lines.extend(
            (
                "",
                f"Исключений вне текущего отбора: {outcome.inactive_exclusions}. "
                "Они не входят в текущую выборку и не перечисляются.",
            )
        )
    for status in ("conflict", "new", "changed", "unchanged"):
        if sections[status]:
            lines.extend(("", titles[status] + ":", *sections[status]))
    return "\n".join(lines)


def _plan_price(kopecks: int) -> str:
    rubles, kopecks = divmod(kopecks, 100)
    return f"{rubles},{kopecks:02d}"


def run_scales(
    settings: Settings,
    keys: list[str],
    action: Action,
    get_secret: SecretReader,
    on_progress: Callable[[str], None],
    on_result: Callable[[Outcome], None],
    *,
    prepared: dict[str, CatalogResult | str] | None = None,
    diagnostics_directory: Path | None = None,
    on_scale_progress: Callable[[ScaleProgress], None] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    on_warning: Callable[[str, str], None] | None = None,
) -> None:
    directory = (
        diagnostics_directory if diagnostics_directory is not None else data_dir()
    )
    total = len(keys)

    def report_scale(key: str, index: int, message: str) -> None:
        if on_scale_progress is not None:
            on_scale_progress(ScaleProgress(key, message, index, total))

    with operation_lock("exchange"):
        catalogs: dict[str, CatalogResult | str] = {}
        if action == "sync":
            if prepared is None:
                on_progress("Чтение товаров и цен из 1С…")
                with Trace("Подготовка выгрузки", directory) as trace:
                    catalogs = asyncio.run(
                        prepare_upload(settings, keys, get_secret, trace=trace)
                    )
            else:
                catalogs = prepared
        stopped = False
        for index, key in enumerate(keys, 1):
            scale = settings.scales[key]
            if (
                action == "sync"
                and not stopped
                and stop_requested is not None
                and stop_requested()
            ):
                stopped = True
            if stopped:
                on_result(
                    Outcome(
                        key,
                        scale.name,
                        False,
                        UNPROCESSED_MESSAGE,
                        unprocessed=True,
                    )
                )
                continue
            on_progress(
                f"{scale.name}: {'проверка связи' if action == 'check' else 'выгрузка'}…"
            )
            title = "Проверка связи" if action == "check" else "Выгрузка на весы"
            partial_result = False
            warnings: list[str] = []
            with Trace(title, directory, transport=scale.transport.value) as trace:
                trace.note(
                    f"Порт весов: {scale.port}. Локальный порт: {scale.local_port or 'авто'}."
                )
                try:
                    with trace.step(title):
                        if action == "check":
                            report_scale(key, index, "Подключение к весам…")
                            capacity = check_scale(
                                scale, get_secret(scale.password_env), trace=trace
                            )
                            message = f"На связи, вместимость — {capacity} ПЛУ."
                            trace.note(f"Вместимость: {capacity} ПЛУ.")
                        else:
                            catalog = catalogs.get(
                                scale.profile, "Ассортимент не подготовлен."
                            )
                            if isinstance(catalog, str):
                                raise ValueError(catalog)
                            mode = (
                                "пакетный" if scale.batch_upload else "последовательный"
                            )
                            trace.note(f"Режим выгрузки: {mode}.")
                            lookup_scope = (
                                "для пустых ПЛУ"
                                if scale.lookup_new_plu_only
                                else "для всех ПЛУ"
                            )
                            if not scale.verify_item_code:
                                lookup_scope = "выключен"
                            trace.note(
                                f"Поиск по коду: {lookup_scope}. "
                                f"Таймаут ответа: {scale.timeout:g} с.",
                                level="DEBUG",
                            )
                            upload = (
                                upload_scale_batch
                                if scale.batch_upload
                                else upload_scale
                            )
                            if on_scale_progress is None:
                                result = upload(
                                    scale,
                                    get_secret(scale.password_env),
                                    catalog.products,
                                    trace=trace,
                                )
                            else:
                                result = upload(
                                    scale,
                                    get_secret(scale.password_env),
                                    catalog.products,
                                    trace=trace,
                                    on_progress=partial(report_scale, key, index),
                                )
                            verified_writes = scale.verify_plu and (
                                not scale.upload_descriptions or scale.verify_messages
                            )
                            label = "Подтверждено" if verified_writes else "Принято"
                            message = (
                                f"{label} {result.confirmed}, записано {result.written} "
                                f"({mode} режим)."
                            )
                            if not scale.verify_plu:
                                message += " Контрольное чтение ПЛУ отключено."
                            if scale.upload_descriptions and not scale.verify_messages:
                                message += " Контрольное чтение описаний отключено."
                            if zero_price_count := catalog.zero_price_count:
                                message += f" Товаров в выгрузке с ценой 0,00 ₽/кг: {zero_price_count}."
                            trace.note(message)
                            if catalog.skipped:
                                partial_result = True
                                trace.note(
                                    f"Пропущено товаров: {len(catalog.skipped)}.",
                                    level="WARNING",
                                )
                                message += (
                                    f" Пропущено товаров: {len(catalog.skipped)}. "
                                    "Ранее записанные данные этих товаров не изменились."
                                )
                            if catalog.excluded:
                                trace.note(
                                    f"Исключено вручную товаров: "
                                    f"{len(catalog.excluded)}."
                                )
                                message += (
                                    f" Исключено вручную: {len(catalog.excluded)}. "
                                    "Эти товары не отправляются на весы; "
                                    "прежние записи на весах не удаляются."
                                )
                            if catalog.inactive_exclusions:
                                trace.note(
                                    "Исключений вне текущего отбора: "
                                    f"{catalog.inactive_exclusions}."
                                )
                                message += (
                                    " Исключений вне текущего отбора: "
                                    f"{catalog.inactive_exclusions}. "
                                    "Они не входят в текущую выборку и не перечисляются."
                                )
                            if catalog.skipped:
                                skips = [
                                    issue.message()
                                    for issue in catalog.issues
                                    if issue.action == "skip"
                                ]
                                message += "\n\n" + "\n".join(skips or catalog.skipped)
                            warnings = warning_messages(catalog.issues)
                            if warnings and on_warning is None:
                                message += "\n\nЗамечания к данным 1С:\n" + "\n".join(
                                    warnings
                                )
                            if catalog.excluded:
                                message += (
                                    "\n\nИсключённые вручную товары:\n"
                                    + "\n".join(catalog.excluded)
                                )
                except (OSError, ValueError, ScaleError) as error:
                    ok, message = False, describe_error(error)
                else:
                    ok = True
            if on_warning is not None:
                for warning in warnings:
                    on_warning(scale.name, warning)
            on_result(
                Outcome(
                    key,
                    scale.name,
                    ok,
                    message,
                    trace.reference,
                    partial=ok and partial_result,
                )
            )
