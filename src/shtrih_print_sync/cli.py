"""Технический интерфейс для настройки и испытаний."""

import argparse
import asyncio
import sys
from pathlib import Path

from filelock import Timeout

from .config import Settings, Source, load_settings, secret
from .jobs import (
    SOURCE_ERRORS,
    Outcome,
    describe_error,
    format_write_plan,
    open_source,
    plan_scales,
    preview_catalog,
    run_scales,
    source_error_message,
    source_for_profile,
    warning_messages,
)


async def show_metadata(source: Source, entity: str | None) -> None:
    try:
        async with open_source(source, secret) as infobase:
            names = [entity] if entity else await infobase.entity_sets()
            for name in names:
                info = await infobase.entity_type_for_set(name)
                print(name)
                for field in info.properties:
                    print(f"  {field.name}: {field.type}")
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None


def select_scales(settings: Settings, target: str | None) -> list[str]:
    if not settings.scales:
        raise ValueError("В настройках нет включённых весов.")
    if target is None:
        return list(settings.scales)
    if target not in settings.scales:
        raise ValueError(f"Включённые весы «{target}» не найдены.")
    return [target]


def select_source(
    settings: Settings, source_id: str | None = None
) -> tuple[str, Source]:
    sources = settings.sources
    if not sources:
        raise ValueError("В настройках нет источников 1С.")
    if source_id is None:
        if len(sources) == 1:
            return next(iter(sources.items()))
        raise ValueError(
            "В настройках несколько источников 1С. Укажите --source: "
            + ", ".join(sources)
        )
    if source_id not in sources:
        raise ValueError(
            f"Источник «{source_id}» не найден. Доступные: " + ", ".join(sources)
        )
    return source_id, sources[source_id]


def _exit_code(*, strict: bool, failed: bool = False, partial: bool = False) -> int:
    if failed:
        return 1
    return 3 if strict and partial else 0


def _warning(name: str, message: str) -> None:
    print(f"{name}: {message}", file=sys.stderr)


def run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    for key, reason in getattr(settings, "disabled_scale_errors", {}).items():
        _warning(key, f"Весы отключены. Исправьте перед включением: {reason}")
    strict = getattr(args, "strict", False)
    if args.command == "metadata":
        source_id, source = select_source(settings, args.source_id)
        try:
            asyncio.run(show_metadata(source, args.target))
        except SOURCE_ERRORS as error:
            raise ValueError(
                source_error_message(source, error, source_id=source_id)
            ) from None
        return 0
    if args.command == "preview":
        profile = settings.profiles.get(args.target)
        if profile is None:
            raise ValueError(f"Профиль «{args.target}» не найден.")
        source_id, source = source_for_profile(settings, profile, args.target)
        try:
            catalog = asyncio.run(preview_catalog(source, profile, secret))
        except SOURCE_ERRORS as error:
            raise ValueError(
                source_error_message(source, error, source_id=source_id)
            ) from None
        print("ПЛУ\tКод\tЦена за кг\tНазвание")
        for item in catalog.products:
            rubles, kopecks = divmod(item.price_kopecks, 100)
            print(f"{item.plu}\t{item.code}\t{rubles}.{kopecks:02d}\t{item.name}")
        print(f"Всего: {len(catalog.products)}")
        if catalog.skipped:
            print(f"Пропущено товаров: {len(catalog.skipped)}", file=sys.stderr)
            for item in catalog.skipped:
                print(item, file=sys.stderr)
        if catalog.excluded:
            print(f"Исключено вручную: {len(catalog.excluded)}", file=sys.stderr)
            for name in catalog.excluded:
                print(name, file=sys.stderr)
        if catalog.inactive_exclusions:
            print(
                f"Исключений вне текущего отбора: {catalog.inactive_exclusions}",
                file=sys.stderr,
            )
        for warning in warning_messages(catalog.issues):
            _warning(args.target, warning)
        return _exit_code(strict=strict, partial=bool(catalog.skipped))

    if args.command == "plan":
        results = plan_scales(settings, select_scales(settings, args.target), secret)
        print(
            "\n\n".join(
                format_write_plan(result, include_warnings=False) for result in results
            )
        )
        for result in results:
            for warning in warning_messages(result.issues):
                _warning(result.name, warning)
        return _exit_code(
            strict=strict,
            failed=any(not result.ok for result in results),
            partial=any(result.skipped for result in results),
        )

    failed = False
    partial = False

    def show_result(outcome: Outcome) -> None:
        nonlocal failed, partial
        print(
            f"{outcome.name}: {outcome.message}",
            file=sys.stdout if outcome.ok else sys.stderr,
        )
        failed = failed or not outcome.ok
        partial = partial or outcome.partial

    run_scales(
        settings,
        select_scales(settings, args.target),
        args.command,
        secret,
        lambda _progress: None,
        show_result,
        on_warning=_warning,
    )
    return _exit_code(strict=strict, failed=failed, partial=partial)


def main() -> int:
    parser = argparse.ArgumentParser(description="Выгрузка товаров в весы ШТРИХ-ПРИНТ.")
    parser.add_argument(
        "--config", type=Path, default=Path("config.toml"), help="Файл настроек"
    )
    strict_help = "Вернуть код 3 при пропуске товаров в preview, plan или sync"
    parser.add_argument("--strict", action="store_true", help=strict_help)
    commands = parser.add_subparsers(dest="command", required=True)
    metadata = commands.add_parser(
        "metadata", help="Показать опубликованные ресурсы 1С"
    )
    metadata.add_argument(
        "--source", dest="source_id", help="Идентификатор источника 1С"
    )
    metadata.add_argument("target", nargs="?", help="Имя набора")
    preview = commands.add_parser(
        "preview", help="Проверить товары без обращения к весам"
    )
    preview.add_argument("target", help="Идентификатор профиля")
    check = commands.add_parser(
        "check", help="Проверить соединение с весами без записи"
    )
    check.add_argument("target", nargs="?", help="Идентификатор весов")
    plan = commands.add_parser(
        "plan", help="Сравнить товары и цены из 1С с весами без записи"
    )
    plan.add_argument("target", nargs="?", help="Идентификатор весов")
    sync = commands.add_parser("sync", help="Выгрузить товары")
    sync.add_argument("target", nargs="?", help="Идентификатор весов")
    for command in (preview, plan, sync):
        command.add_argument(
            "--strict", action="store_true", default=argparse.SUPPRESS, help=strict_help
        )
    try:
        return run(parser.parse_args())
    except Timeout:
        print("Другая выгрузка или проверка весов уже выполняется.", file=sys.stderr)
        return 1
    except SOURCE_ERRORS as error:
        print(describe_error(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Операция прервана.", file=sys.stderr)
        return 130
