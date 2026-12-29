"""Состояние фонового обмена в том же профиле Windows, что и журнал кассира."""

import json
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from ...application.automation import snapshot
from ...domain.catalog import CatalogResult
from ...domain.schedule import Schedule
from ...domain.settings import Scale, Settings

PROTOCOL = 1


def fingerprint(value: object) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def endpoint(scale: Scale) -> str:
    return f"{scale.host.lower()}:{scale.port}"


@dataclass
class Rule:
    spec: Schedule
    config: str
    phase: str = "test"
    revision: str = field(default_factory=lambda: uuid4().hex)
    last_slot: str = ""
    preview: dict[str, str] = field(default_factory=dict)
    report: str = ""


@dataclass
class State:
    protocol: int = PROTOCOL
    rules: dict[str, Rule] = field(default_factory=dict)
    cashier: bool = False
    pause: str = ""
    heartbeat: str = ""
    status: str = ""
    notices: list[str] = field(default_factory=list)

    def note(self, now: datetime, text: str) -> None:
        self.notices.insert(0, f"{now.astimezone():%d.%m %H:%M} · {text}")
        del self.notices[100:]

    def paused(self, now: datetime) -> bool:
        return bool(self.pause) and datetime.fromisoformat(self.pause) > now


@dataclass
class Device:
    config: str = ""
    accepted: list[str] = field(default_factory=list)
    confirmed: str = ""
    checked: str = ""
    synced: str = ""
    unchanged: int = 0
    failed: bool = False
    message: str = ""
    hold: str = ""
    reviewed: list[str] = field(default_factory=list)
    owned: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    pending: dict[str, str] = field(default_factory=dict)
    attempt: int = 0
    retry: str = ""
    run: str = ""


class AutomationStore:
    def __init__(self, directory: Path) -> None:
        self.path = directory / "automation.sqlite3"

    @contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            yield db

    @contextmanager
    def edit(self, updates: dict[str, Device] | None = None) -> Generator[State]:
        with self._transaction() as db:
            row = db.execute("SELECT body FROM records WHERE id='control'").fetchone()
            body = json.loads(row[0]) if row else {}
            rules = body.pop("rules", {})
            state = State(**body)
            if state.protocol != PROTOCOL:
                raise ValueError(
                    "Несовместимая версия службы. Обновите службу и программу вместе."
                )
            for key, item in rules.items():
                spec = item.pop("spec")
                for name in ("times", "days", "scales", "groups"):
                    spec[name] = tuple(spec[name])
                state.rules[key] = Rule(Schedule(**spec), **item)
            yield state
            if updates:
                db.executemany(
                    "INSERT OR REPLACE INTO records VALUES(?,?)",
                    [
                        (address, json.dumps(asdict(device)))
                        for address, device in updates.items()
                    ],
                )
            encoded = json.dumps(asdict(state))
            if not row or encoded != row[0]:
                db.execute(
                    "INSERT OR REPLACE INTO records VALUES('control',?)", (encoded,)
                )

    def read(self) -> State:
        if not self.path.exists():
            return State()
        with self.edit() as state:
            return state

    def devices(self) -> dict[str, Device]:
        if not self.path.exists():
            return {}
        with self._transaction() as db:
            return {
                key: Device(**json.loads(body))
                for key, body in db.execute(
                    "SELECT id,body FROM records WHERE id <> 'control'"
                )
            }

    def save(self, address: str, device: Device) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT OR REPLACE INTO records VALUES(?,?)",
                (address, json.dumps(asdict(device))),
            )

    def request(self, key: str, spec: Schedule, config: str) -> None:
        with self.edit() as state:
            state.rules[key] = Rule(spec, config)
            state.note(
                datetime.now(UTC), f"{spec.name}: запрошена проверка без записи."
            )

    def activate(
        self, key: str, revision: str, config: str, *, at: datetime | None = None
    ) -> None:
        with self.edit() as state:
            rule = state.rules.get(key)
            if (
                not rule
                or rule.phase != "ready"
                or rule.revision != revision
                or rule.config != config
            ):
                raise ValueError("Повторите проверку расписания.")
            if not rule.preview:
                raise ValueError("Нет проверенных весов.")
            rule.phase = "on"
            now = at or datetime.now(UTC)
            current, _ = rule.spec.slots(now)
            rule.last_slot = current[0] if current else ""
            state.note(
                now, f"{rule.spec.name}: запись разрешена со следующего запуска."
            )

    def disable(self, key: str, *, remove: bool = False) -> None:
        with self.edit() as state:
            if key in state.rules:
                rule = state.rules[key]
                rule.phase = "off"
                if remove:
                    del state.rules[key]
                state.note(
                    datetime.now(UTC), f"{rule.spec.name}: расписание отключено."
                )

    def manual_start(self, scale: Scale) -> Device | None:
        if not self.path.exists():
            return None
        address = endpoint(scale)
        device = self.devices().get(address, Device())
        if (
            not device.owned
            and not device.confirmed
            and not any(r.phase == "on" for r in self.read().rules.values())
        ):
            return None
        blocked = bool(device.hold)
        device.confirmed = ""
        device.pending.clear()
        device.owned.clear()
        device.missing.clear()
        device.hold = (
            device.hold or "Ручная запись: проверьте результат перед возобновлением."
        )
        self.save(address, device)
        return None if blocked else device

    def manual_success(
        self, device: Device, scale: Scale, catalog: CatalogResult
    ) -> None:
        try:
            data = snapshot(catalog, scale)
        except ValueError:
            return
        device.confirmed = json.dumps(asdict(data))
        device.hold = ""
        device.failed = False
        device.unchanged = 0
        device.message = "Ручная выгрузка подтверждена."
        device.synced = datetime.now(UTC).isoformat()
        self.save(endpoint(scale), device)

    def unresolved(self, address: str) -> list[str]:
        journal = self.path.with_name("history.sqlite3")
        if not journal.is_file():
            return []
        with closing(sqlite3.connect(journal)) as db:
            return [
                run
                for run, target in db.execute(
                    "SELECT run_id,target FROM results WHERE sync_marker <> 0"
                )
                if target.lower().endswith("@" + address)
            ]

    def resolve(self, address: str, settings: Settings) -> None:
        # Вызывается администратором под блокировкой обмена после сверки ПЛУ.
        device = self.devices()[address]
        device.reviewed = self.unresolved(address)
        device.hold = ""
        device.message = "Нужна новая проверка расписания."
        device.failed = False
        device.unchanged = 0
        device.pending.clear()
        device.confirmed = ""
        device.owned.clear()
        device.missing.clear()
        keys = {k for k, scale in settings.scales.items() if endpoint(scale) == address}
        with self.edit({address: device}) as state:
            for rule in state.rules.values():
                if keys.intersection(rule.preview):
                    rule.phase = "off"
            state.note(
                datetime.now(UTC),
                f"Администратор подтвердил сверку {address}. Связанные расписания отключены.",
            )

    def pause(self, minutes: int, *, admin: bool) -> None:
        now = datetime.now(UTC)
        with self.edit() as state:
            if not admin and (not state.cashier or minutes != 30 or state.paused(now)):
                raise ValueError("Приостановка недоступна.")
            state.pause = (
                (now + timedelta(minutes=minutes)).isoformat() if minutes else ""
            )
            who = "Администратор" if admin else "Кассир"
            state.note(
                now,
                f"{who}: пауза на {minutes} мин."
                if minutes
                else "Администратор: возобновление.",
            )
