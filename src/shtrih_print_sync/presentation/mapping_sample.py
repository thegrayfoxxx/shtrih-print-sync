import json

from ..application.mapping_sample import MappingSample


def _format_value(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, (str, int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, default=str)


def format_mapping_sample(sample: MappingSample) -> str:
    """Показать образцы отдельными подписанными блоками."""
    blocks: list[str] = []
    for section in sample.sections:
        lines = [f"{section.label} (поля: {', '.join(section.fields)}):"]
        if section.rows:
            for index, row in enumerate(section.rows, start=1):
                values = "; ".join(
                    f"{field}={_format_value(row.get(field))}"
                    for field in section.fields
                )
                lines.append(f"  {index}. {values}")
        else:
            lines.append("  Строк для примера нет.")
        if section.note:
            lines.append(f"  {section.note}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
