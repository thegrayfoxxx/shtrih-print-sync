"""Текст отчёта, включая частично сохранившиеся операции."""


def _render_event(event: dict[str, object]) -> str:
    level = event.get("level", "INFO")
    elapsed = event.get("elapsed_ms", 0)
    message = event.get("message", "")
    plu = event.get("plu")
    product = f"ПЛУ {plu} · " if plu is not None else ""
    return f"[{level}] +{elapsed} мс · {product}{message}"


def _event_seq(record: dict[str, object]) -> int:
    value = record.get("seq")
    return value if isinstance(value, int) else 0


def _report_header(
    op: str,
    start: dict[str, object] | None,
    events: list[dict[str, object]],
) -> list[str]:
    start = start or {}
    ts = start.get("ts")
    if ts is None and events:
        ts = events[0].get("ts")
    lines = [f"Операция {op}" + (f" · {ts}" if ts else "")]
    action = start.get("action")
    lines.append(f"Действие: {action if action else '(не сохранилось)'}")
    if start.get("channel"):
        lines.append(f"Канал: {start['channel']}")
    level = start.get("level")
    if level:
        budget = start.get("max_mib")
        suffix = f" · Бюджет: {budget} МиБ" if budget is not None else ""
        lines.append(f"Уровень: {level}{suffix}")
    return lines


def render_report(
    op: str,
    start: dict[str, object] | None,
    end: dict[str, object] | None,
    events: list[dict[str, object]],
    notes: list[str],
) -> str:
    lines = _report_header(op, start, events)
    if end:
        lines.append(f"Длительность: {end.get('duration_ms', 0)} мс")
        lines.append(
            f"События: {end.get('events', len(events))} · "
            f"Предупреждений: {end.get('warnings', 0)} · "
            f"Ошибок: {end.get('errors', 0)}"
        )
    else:
        lines.append("Длительность: (не сохранилось)")
        lines.append(f"События: {len(events)}")
    lines.extend(_render_event(event) for event in events)
    if end and end.get("ts"):
        lines.append(f"Завершение: {end['ts']}")
    if notes:
        lines.extend(f"Сохранность: {note}" for note in notes)
    elif start is not None and end is not None and end.get("ts"):
        lines.append("Сохранность: полная (начало и конец записи найдены).")
    return "\n".join(lines)


def render_records(
    op: str,
    records: list[dict[str, object]],
    *,
    fallback: str | None = None,
) -> str:
    if not records:
        return fallback or (
            f"Отчёт операции {op} недоступен: срок хранения истёк "
            "или файлы диагностики удалены."
        )
    start = next((record for record in records if record.get("type") == "start"), None)
    end = next((record for record in records if record.get("type") == "end"), None)
    events = [record for record in records if record.get("type") == "event"]
    events.sort(key=_event_seq)
    notes = _retention_notes(start, end, events)
    return render_report(op, start, end, events, notes)


def _retention_notes(
    start: dict[str, object] | None,
    end: dict[str, object] | None,
    events: list[dict[str, object]],
) -> list[str]:
    notes: list[str] = []
    if start is None:
        notes.append("начало операции не сохранилось: часть журнала удалена ротацией.")
    if end is None:
        notes.append(
            "завершение операции не сохранилось: операция ещё выполняется "
            "или журнал удалён."
        )
    expected = end.get("events") if end else None
    if isinstance(expected, int) and len(events) < expected:
        notes.append(
            f"часть событий удалена ротацией: сохранилось {len(events)} из {expected}."
        )
    elif not isinstance(expected, int):
        seqs = [seq for record in events if (seq := _event_seq(record))]
        if seqs:
            missing = max(seqs) - len(set(seqs))
            if missing > 0:
                notes.append(f"часть событий удалена ротацией: не хватает {missing}.")
    return notes
