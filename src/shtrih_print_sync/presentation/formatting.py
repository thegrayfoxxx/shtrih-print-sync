"""Тексты для предпросмотра, плана, выгрузки и журнала."""

from uuid import UUID

from ..application.results import ScalePlanOutcome, UploadResult
from ..domain.catalog import CatalogSummary
from ..domain.settings import DEFAULT_SOURCE_ID, Settings, Source


def warning_overview(summary: CatalogSummary) -> str:
    parts = []
    zeros = summary.explicit_zeros + summary.substituted_zeros
    if zeros:
        parts.append(f"С ценой 0,00 ₽/кг: {zeros}.")
        parts.append(f"Явная нулевая цена из 1С: {summary.explicit_zeros}.")
        parts.append(f"Подстановка нуля: {summary.substituted_zeros}.")
        parts.append("При нулевой стоимости товара обычная этикетка не печатается.")
    if summary.shortened_names:
        parts.append(f"Сокращённые названия: {summary.shortened_names}.")
    if summary.converted_shelf_lives:
        parts.append(f"Пересчитан срок годности: {summary.converted_shelf_lives}.")
    if summary.warnings:
        parts.append(f"Предупреждений: {len(summary.warnings)}.")
    return " ".join(parts)


def warning_lines(summary: CatalogSummary) -> list[str]:
    overview = warning_overview(summary)
    lines = [overview] if overview else []
    lines.extend(issue.message() for issue in summary.warnings)
    return lines


def catalog_notes(summary: CatalogSummary, *, include_warnings: bool = True) -> str:
    sections = []
    if summary.skipped:
        sections.append(
            "\n".join(
                (
                    f"Пропущено товаров: {len(summary.skipped)}",
                    *summary.skipped,
                    "Ранее записанные данные пропущенных товаров останутся на весах.",
                )
            )
        )
    if summary.excluded:
        sections.append(
            "\n".join(
                (
                    f"Исключено вручную: {len(summary.excluded)}",
                    *summary.excluded,
                    "Эти товары не отправляются на весы; прежние записи на весах не удаляются.",
                )
            )
        )
    if summary.inactive_exclusions:
        sections.append(
            f"Исключений вне текущего отбора: {summary.inactive_exclusions}. "
            "Они не входят в текущую выборку и не перечисляются."
        )
    if include_warnings and (warnings := warning_lines(summary)):
        sections.append("\n".join(warnings))
    return "\n\n".join(sections)


def display_price_kind_title(value: str) -> str:
    title = value.strip()
    if not title:
        return ""
    try:
        UUID(title)
    except ValueError:
        return title
    return ""


def format_write_plan(
    outcome: ScalePlanOutcome, *, include_warnings: bool = True
) -> str:
    heading = f"{outcome.name} — план записи без изменения весов"
    price_kind_title = display_price_kind_title(outcome.price_kind_title)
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
    summary = outcome.summary
    if outcome.error:
        lines = [heading]
        if context:
            lines.append(context)
        lines.append(f"План не построен: {outcome.error}")
        if notes := catalog_notes(summary, include_warnings=include_warnings):
            lines.extend(("", notes))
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
    if sections["conflict"]:
        lines.append(
            "Сначала устраните конфликты: обычная выгрузка на эти весы остановится до записи."
        )
    if notes := catalog_notes(summary, include_warnings=include_warnings):
        lines.extend(("", notes))
    for status in ("conflict", "new", "changed", "unchanged"):
        if sections[status]:
            lines.extend(("", titles[status] + ":", *sections[status]))
    return "\n".join(lines)


def _plan_price(kopecks: int) -> str:
    rubles, kopecks = divmod(kopecks, 100)
    return f"{rubles},{kopecks:02d}"


def upload_summary(result: UploadResult) -> str:
    text = (
        f"Совпало: {result.matched}. Записано и сверено: {result.verified}. "
        f"Принято без сверки: {result.accepted}."
    )
    for label, count in (
        ("Частично записано", result.partial),
        ("Результат неизвестен", result.unknown),
        ("Не отправлено на запись", result.not_sent),
        ("Отклонено или не прошло сверку", result.failed),
    ):
        if count:
            text += f" {label}: {count}."
    if result.total_lines:
        text += (
            f" Строк описаний: сверено {result.verified_lines}, "
            f"принято без сверки {result.accepted_lines}, к записи {result.total_lines}."
        )
    return text


def format_upload(
    result: UploadResult, mode: str, *, verify_plu: bool, verify_descriptions: bool
) -> str:
    label = "Подтверждено"
    if result.accepted:
        label = "Обработано" if result.confirmed else "Принято"
    message = (
        f"{label} {result.confirmed + result.accepted}, записано {result.written} "
        f"({mode} режим).\n{upload_summary(result)}"
    )
    if not verify_plu:
        message += " Контрольное чтение ПЛУ отключено."
    if not verify_descriptions:
        message += " Контрольное чтение описаний отключено."
    return message


def _safe_source_name(text: str) -> bool:
    return bool(text) and not any(part in text for part in ("://", "@", "\n", "\r"))


def source_label(source: Source, source_id: str = DEFAULT_SOURCE_ID) -> str:
    """Безопасное имя источника для сообщений: без адреса публикации и секретов."""
    if source.title and _safe_source_name(source.title.strip()):
        return source.title.strip()
    if source_id != DEFAULT_SOURCE_ID and _safe_source_name(source_id):
        return source_id
    return "1С"


def source_diagnostic_label(source: Source, source_id: str) -> str:
    label = source_label(source, source_id)
    return f"{source_id} ({label})" if _safe_source_name(source_id) else label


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


def profile_price_kind_title(settings: Settings, profile_key: str) -> str:
    profile = settings.profiles.get(profile_key)
    if profile is None or not isinstance(profile.price_kind_title, str):
        return ""
    return display_price_kind_title(profile.price_kind_title)
