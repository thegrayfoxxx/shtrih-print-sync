"""Общие операции для технических команд и окна кассира."""

import asyncio
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from aiohttp import ClientError
from filelock import FileLock
from python_1c_odata import Infobase, ODataError

from .catalog import CatalogResult
from .config import Profile, Settings, Source
from .odata import product_key, read_catalog, read_rows
from .scale import ScaleError, check_scale, upload_scale

type SecretReader = Callable[[str], str]
type Action = Literal["check", "sync"]

SOURCE_ERRORS = (ClientError, ODataError, KeyError, OSError, ValueError)


@dataclass(frozen=True)
class Outcome:
    key: str
    name: str
    ok: bool
    message: str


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
    source: Source, profile: Profile, get_secret: SecretReader
) -> CatalogResult:
    async with open_source(source, get_secret) as infobase:
        return await read_catalog(infobase, profile)


async def list_products(
    source: Source,
    entity: str,
    name: str,
    odata_filter: str,
    get_secret: SecretReader,
) -> list[tuple[str, str]]:
    async with open_source(source, get_secret) as infobase:
        rows = await read_rows(infobase, entity, ["Ref_Key", name], odata_filter)
    return sorted(
        ((str(UUID(product_key(row["Ref_Key"]))), str(row[name])) for row in rows),
        key=lambda item: (item[1].casefold(), item[0]),
    )


async def prepare_profiles(
    settings: Settings, keys: Iterable[str], get_secret: SecretReader
) -> dict[str, CatalogResult | str]:
    catalogs: dict[str, CatalogResult | str] = {}
    async with open_source(settings.source, get_secret) as infobase:
        for key in dict.fromkeys(keys):
            try:
                catalogs[key] = await read_catalog(infobase, settings.profiles[key])
            except SOURCE_ERRORS as error:
                catalogs[key] = describe_error(error)
    return catalogs


async def prepare_upload(
    settings: Settings, keys: Iterable[str], get_secret: SecretReader
) -> dict[str, CatalogResult | str]:
    profiles = [settings.scales[key].profile for key in keys]
    try:
        return await prepare_profiles(settings, profiles, get_secret)
    except SOURCE_ERRORS as error:
        return dict.fromkeys(profiles, describe_error(error))


def run_scales(
    settings: Settings,
    keys: list[str],
    action: Action,
    get_secret: SecretReader,
    on_progress: Callable[[str], None],
    on_result: Callable[[Outcome], None],
    *,
    prepared: dict[str, CatalogResult | str] | None = None,
) -> None:
    with operation_lock("exchange"):
        catalogs: dict[str, CatalogResult | str] = {}
        if action == "sync":
            if prepared is None:
                on_progress("Чтение товаров и цен из 1С…")
                catalogs = asyncio.run(prepare_upload(settings, keys, get_secret))
            else:
                catalogs = prepared
        for key in keys:
            scale = settings.scales[key]
            on_progress(
                f"{scale.name}: {'проверка связи' if action == 'check' else 'выгрузка'}…"
            )
            try:
                if action == "check":
                    capacity = check_scale(scale, get_secret(scale.password_env))
                    message = f"На связи, вместимость — {capacity} ПЛУ."
                else:
                    catalog = catalogs.get(scale.profile, "Ассортимент не подготовлен.")
                    if isinstance(catalog, str):
                        raise ValueError(catalog)
                    result = upload_scale(
                        scale, get_secret(scale.password_env), catalog.products
                    )
                    message = (
                        f"Подтверждено {result.confirmed}, записано {result.written}."
                    )
                    if catalog.skipped:
                        message += f" Пропущено товаров: {len(catalog.skipped)}."
                        message += "\n\n" + "\n".join(catalog.skipped)
                outcome = Outcome(key, scale.name, True, message)
            except (OSError, ValueError, ScaleError) as error:
                outcome = Outcome(key, scale.name, False, describe_error(error))
            on_result(outcome)
