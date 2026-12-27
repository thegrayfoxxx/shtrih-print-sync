"""Подготовка профилей: один сеанс на источник, одна дата на все источники."""

from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from datetime import datetime

from ..domain.catalog import CatalogResult
from ..domain.settings import Profile, Settings, Source
from .results import PreparationError, PreparationResult


async def prepare_profiles[Session](
    settings: Settings,
    keys: Iterable[str],
    *,
    cutoff: datetime,
    connect: Callable[[Source], AbstractAsyncContextManager[Session]],
    read: Callable[[Session, str, Profile, Source, datetime], Awaitable[CatalogResult]],
    describe: Callable[[Source, str, str | None, Exception], str],
    missing: Callable[[str], None],
) -> dict[str, PreparationResult]:
    profiles = list(dict.fromkeys(keys))
    grouped: dict[str, list[str]] = {}
    catalogs: dict[str, PreparationResult] = {}
    for key in profiles:
        profile = settings.profiles.get(key)
        if profile is None:
            message = f"Не найден профиль «{key}»."
            missing(message)
            catalogs[key] = PreparationError("prepare", "", key, message)
            continue
        grouped.setdefault(profile.source_id, []).append(key)

    for source_id, profile_keys in grouped.items():
        source = settings.sources.get(source_id)
        if source is None:
            message = f"Не найден источник «{source_id}»."
            missing(message)
            for key in profile_keys:
                catalogs[key] = PreparationError("source", source_id, key, message)
            continue
        try:
            async with connect(source) as session:
                for key in profile_keys:
                    try:
                        catalogs[key] = await read(
                            session, key, settings.profiles[key], source, cutoff
                        )
                    except Exception as error:
                        message = describe(source, source_id, key, error)
                        catalogs[key] = PreparationError(
                            "catalog", source_id, key, message
                        )
        except Exception as error:
            message = describe(source, source_id, None, error)
            # Сбой закрытия сеанса не отменяет уже прочитанные профили.
            for key in profile_keys:
                catalogs.setdefault(
                    key, PreparationError("session", source_id, key, message)
                )
    return {key: catalogs[key] for key in profiles}
