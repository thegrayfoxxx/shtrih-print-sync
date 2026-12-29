"""Локальное календарное время расписания не зависит от часового пояса базы."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from .settings import Settings
from .timezones import iana_timezone


@dataclass(frozen=True)
class Schedule:
    name: str
    mode: Literal["fixed", "interval", "changes"]
    scales: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    days: tuple[int, ...] = tuple(range(7))
    timezone: str = "Europe/Moscow"
    times: tuple[int, ...] = (450,)
    start: int = 0
    end: int = 0
    minutes: int = 5
    reaction: Literal["stop", "warn", "log"] = "stop"
    percent: int = 30
    share: int = 20
    delete_missing: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip() or not (self.scales or self.groups):
            raise ValueError("Укажите название и выберите весы или группы.")
        if self.mode not in ("fixed", "interval", "changes") or self.reaction not in (
            "stop",
            "warn",
            "log",
        ):
            raise ValueError("Неизвестный режим расписания.")
        if not self.days or not set(self.days) <= set(range(7)):
            raise ValueError("Выберите дни недели.")
        if not self.times or any(
            not 0 <= t < 1440 for t in (*self.times, self.start, self.end)
        ):
            raise ValueError("Укажите время в формате ЧЧ:ММ.")
        if not 1 <= self.minutes <= 1440:
            raise ValueError("Интервал должен быть от 1 до 1440 минут.")
        if not 1 <= self.percent <= 100 or not 1 <= self.share <= 100:
            raise ValueError("Порог должен быть от 1 до 100%.")
        if type(self.delete_missing) is not bool:
            raise ValueError("Некорректный режим удаления.")
        iana_timezone(self.timezone)

    def targets(self, settings: Settings) -> list[str]:
        keys = set(self.scales)
        for group in self.groups:
            if group not in settings.scale_groups:
                raise ValueError("Группа удалена. Проверьте расписание.")
            keys.update(settings.scale_groups[group].members)
        active = [key for key in settings.scales if key in keys]
        if not active:
            raise ValueError("Нет активных весов.")
        return active

    def _slots(self, day: date, minute: int) -> list[tuple[int, int]]:
        if day.weekday() not in self.days:
            return []
        if self.mode == "fixed":
            # Пропущенный точный запуск актуален ещё 15 минут.
            return [(t, t + 15) for t in self.times]
        end = self.end if self.end > self.start else self.end + 1440
        index = (min(minute, end - 1) - self.start) // self.minutes
        # Нужны только последний и ближайший будущий интервалы.
        first = self.start + max(index, 0) * self.minutes
        return [(t, end) for t in (first, first + self.minutes) if t < end]

    def slots(
        self, now: datetime
    ) -> tuple[tuple[str, datetime] | None, datetime | None]:
        """Ключ последнего слота, крайний срок (UTC) и следующий запуск."""
        if now.tzinfo is None:
            raise ValueError("Время запуска должно содержать часовой пояс.")
        zone = iana_timezone(self.timezone)
        local = now.astimezone(zone)
        current = None
        future = None
        for delta in range(-1, 8):
            day = local.date() + timedelta(days=delta)
            midnight = datetime.combine(day, time(), zone)
            minute = local.hour * 60 + local.minute - delta * 1440
            for start, end in self._slots(day, minute):
                wall = midnight + timedelta(minutes=start)
                instant = wall.astimezone(UTC)
                if instant.astimezone(zone) != wall:
                    continue
                if instant > now:
                    future = min(future, instant) if future else instant
                    continue
                deadline = (midnight + timedelta(minutes=end)).astimezone(UTC)
                key = wall.strftime("%Y-%m-%dT%H:%M")
                if now < deadline and (current is None or key > current[0]):
                    current = (key, deadline)
        return current, future
