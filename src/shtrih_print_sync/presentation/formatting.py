"""Тексты для предпросмотра, плана, выгрузки и журнала."""

from ..catalog import CatalogSummary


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
