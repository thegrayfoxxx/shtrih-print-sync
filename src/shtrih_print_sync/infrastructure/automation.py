"""Один цикл службы. Настройки, журнал, учётная запись и блокировка общие с GUI."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4

from filelock import FileLock, Timeout
from shtrih_print_sdk import ResponseTimeoutError

from ..application.automation import Snapshot, price_warning, snapshot
from ..application.exchange_session import PREPARED_MAX_AGE_SECONDS
from ..application.results import (
    Outcome,
    OutcomeStatus,
    PreparationError,
    PreparationResult,
)
from ..domain.catalog import Product
from ..domain.schedule import Schedule
from ..domain.settings import Scale, Settings
from ..presentation.formatting import format_upload
from . import jobs
from .scales.client import open_scale, read_matching_plu
from .scales.preflight import plan_scale
from .scales.records import CheckedRecord
from .scales.upload import upload_scale
from .storage.automation import (
    AutomationStore,
    Device,
    Rule,
    State,
    endpoint,
    fingerprint,
)
from .storage.config import parse_settings
from .storage.files import operation_lock
from .storage.history import History
from .storage.settings import SettingsStore


def utc_now() -> datetime:
    return datetime.now(UTC)


class StalePrices(ValueError):
    """До записи нужно повторно запросить цены в пределах текущего окна."""


def _confirm_ownership(records: list[CheckedRecord], owned: dict[str, str]) -> Snapshot:
    actual = Snapshot()
    for record in records:
        if record.target is None:
            raise ValueError("Конфликт ПЛУ.")
        plu = str(record.target.number)
        if record.previous is not None:
            actual.prices[plu] = record.previous.price_minor
            actual.goods[plu] = [record.previous.item_code]
            if owned.get(plu) != fingerprint(asdict(record.previous)):
                owned.pop(plu, None)
                continue
        owned[plu] = fingerprint(asdict(record.target))
    return actual


def _deletions(
    device: Device, data: Snapshot, specs: list[Schedule]
) -> tuple[set[str], set[str]]:
    if not all(s.delete_missing for s in specs):
        return set(), set()
    missing = device.owned.keys() - data.goods.keys()
    deleting = missing & set(device.missing)
    if deleting and len(missing) > 1:
        raise ValueError("Массовое удаление заблокировано. Проверьте ассортимент.")
    return missing, deleting


def _unreachable(error: BaseException) -> bool:
    while error is not None:
        if isinstance(error, (ResponseTimeoutError, ConnectionError, TimeoutError)):
            return True
        if error.__cause__ is None:
            break
        error = error.__cause__
    return False


def _catalog(result: PreparationResult, scale: Scale):
    if isinstance(result, PreparationError):
        raise ValueError("Не удалось подготовить ассортимент 1С.")
    return result, snapshot(result, scale)


def _eligible(state: State, config: str, now: datetime) -> bool:
    for rule in state.rules.values():
        if rule.config != config and rule.phase != "off":
            rule.phase = "off"
            rule.report = "Настройки изменились. Проверьте расписание заново."
    return any(
        rule.phase == "test" or (rule.phase == "on" and not state.paused(now))
        for rule in state.rules.values()
    )


def _active_rules(state: State, settings: Settings) -> dict[str, list[Rule]]:
    active: dict[str, list[Rule]] = {}
    for rule in state.rules.values():
        if rule.phase == "on":
            for key in rule.spec.targets(settings):
                active.setdefault(key, []).append(rule)
    return active


def _update_queue(
    device: Device,
    rules: list[Rule],
    slots: dict[str, tuple[str, datetime]],
    now: datetime,
) -> bool:
    valid = {rule.revision for rule in rules}
    before = device.pending
    device.pending = {
        rev: end
        for rev, end in before.items()
        if rev in valid and datetime.fromisoformat(end) > now
    }
    if not device.pending:
        device.attempt = 0
        device.retry = ""
        device.run = ""
    due = valid & slots.keys()
    for rev in due:
        device.pending[rev] = slots[rev][1].isoformat()
    if device.pending and not device.run:
        device.run = uuid4().hex
    return device.pending != before or bool(due)


def _baseline(
    device: Device, key: str, rules: list[Rule], data: Snapshot
) -> tuple[Snapshot, bool]:
    if device.config != rules[0].config:
        device.confirmed = ""
        device.accepted.clear()
        device.owned.clear()
        device.missing.clear()
    first = device.pending.keys() - set(device.accepted)
    if first:
        # После смены допуска обе проверки отсутствия выполняются заново.
        device.missing.clear()
        digest = fingerprint(asdict(data))
        if any(r.preview.get(key) != digest for r in rules if r.revision in first):
            raise ValueError(
                "Данные изменились после проверки. Проверьте расписание заново."
            )
    previous = (
        Snapshot(**json.loads(device.confirmed)) if device.confirmed else Snapshot()
    )
    return previous, bool(first)


class Scheduler:
    def __init__(
        self,
        storage: SettingsStore,
        clock: Callable[[], datetime] = utc_now,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self.storage = storage
        self.directory = storage.path.parent
        self.store = AutomationStore(self.directory)
        self.clock = clock
        self.stopping = stopping

    def tick(self) -> None:
        now = self.clock()
        with self.store.edit() as state:
            if (
                not state.heartbeat
                or (now - datetime.fromisoformat(state.heartbeat)).total_seconds() >= 30
            ):
                state.heartbeat = now.isoformat()
            state.status = "Служба работает"
            if not any(r.phase in ("test", "on") for r in state.rules.values()):
                return
        try:
            with operation_lock("exchange"):
                self._cycle(now)
        except Timeout:
            return

    def _cycle(self, now: datetime) -> None:
        raw = self.storage.read()
        config = fingerprint(raw)
        with self.store.edit() as state:
            if not _eligible(state, config, now):
                return
        settings = parse_settings(raw)
        for key, rule in state.rules.items():
            if rule.phase == "test":
                self._test(key, rule, settings)
                return
        devices = self.store.devices()
        active = _active_rules(state, settings)
        if not self._enqueue(state, active, devices, settings, now):
            return
        due = []
        for key in active:
            device = devices[endpoint(settings.scales[key])]
            if (
                device.pending
                and not device.hold
                and (not device.retry or datetime.fromisoformat(device.retry) <= now)
            ):
                due.append(key)
        if not due:
            return
        history = History(self.directory / "history.sqlite3")
        started = monotonic()
        catalogs = asyncio.run(
            jobs.prepare_upload(settings, due, self.storage.get_secret)
        )
        for key in due:
            if self.stopping() or self.store.read().paused(self.clock()):
                return
            scale = settings.scales[key]
            device = devices[endpoint(scale)]
            self._execute(
                key,
                scale,
                device,
                active[key],
                catalogs[scale.profile],
                history,
                started,
            )

    def _test(self, key: str, rule: Rule, settings: Settings) -> None:
        report = []
        try:
            keys = rule.spec.targets(settings)
            selected = set(rule.spec.scales)
            for group in rule.spec.groups:
                selected.update(settings.scale_groups[group].members)
            if skipped := sorted(selected.difference(keys)):
                report.append(
                    "Пропущены отключённые или отсутствующие весы: "
                    + ", ".join(skipped)
                )
            catalogs = asyncio.run(
                jobs.prepare_upload(settings, keys, self.storage.get_secret)
            )
            for target in keys:
                scale = settings.scales[target]
                result, data = _catalog(catalogs[scale.profile], scale)
                plan = plan_scale(
                    scale, self.storage.get_secret(scale.password_env), result.products
                )
                if any(entry.status == "conflict" for entry in plan):
                    raise ValueError("Конфликт ПЛУ. Проверьте план записи вручную.")
                changed = sum(entry.status != "unchanged" for entry in plan)
                report.append(
                    f"{scale.name} ({endpoint(scale)}), {scale.profile}: {changed} из {len(plan)} к записи."
                )
                rule.preview[target] = fingerprint(asdict(data))
            rule.phase = "ready"
        except Exception as error:
            rule.phase = "off"
            report.append(
                str(error)
                if isinstance(error, ValueError)
                else "Проверка не прошла. Проверьте связь с весами."
            )
        rule.report = "\n".join(report)
        with self.store.edit() as state:
            current = state.rules.get(key)
            if (
                current
                and current.revision == rule.revision
                and current.phase == "test"
            ):
                state.rules[key] = rule
                state.note(self.clock(), f"{rule.spec.name}: {rule.report}")

    def _enqueue(
        self,
        state: State,
        active: dict[str, list[Rule]],
        devices: dict[str, Device],
        settings: Settings,
        now: datetime,
    ) -> bool:
        slots = {}
        for rule in state.rules.values():
            if rule.phase == "on":
                slot, _ = rule.spec.slots(now)
                if slot and slot[0] > rule.last_slot:
                    slots[rule.revision] = slot
        updates = {}
        for key, rules in active.items():
            address = endpoint(settings.scales[key])
            device = devices.setdefault(address, Device())
            if _update_queue(device, rules, slots, now):
                updates[address] = device
        if updates:
            with self.store.edit(updates) as current:
                if current.rules != state.rules or current.paused(now):
                    updates.clear()
                    return False
                for rule in current.rules.values():
                    if rule.revision in slots:
                        rule.last_slot = slots[rule.revision][0]
        return True

    def _execute(
        self,
        key: str,
        scale: Scale,
        device: Device,
        rules: list[Rule],
        result: PreparationResult,
        history: History,
        started: float,
    ) -> None:
        address = endpoint(scale)
        target = f"{key}@{scale.host}:{scale.port}"
        run = device.run
        names = ", ".join(r.spec.name for r in rules if r.revision in device.pending)
        retry = False
        device.attempt += 1
        status = OutcomeStatus.SUCCESS
        try:
            catalog, data = _catalog(result, scale)
            device.checked = self.clock().isoformat()
            message = self._sync(
                key,
                scale,
                device,
                rules,
                catalog.products,
                data,
                history,
                target,
                run,
                started,
            )
            if message is None:
                device.message = "Изменений в 1С нет."
                device.failed = False
                device.unchanged += 1
                device.pending.clear()
                device.retry = ""
                self.store.save(address, device)
                return
        except Exception as error:
            status = OutcomeStatus.ERROR
            device.missing.clear()
            if device.hold:
                message = "Выгрузка не завершена. Требуется сверка ПЛУ."
            elif isinstance(error, StalePrices):
                retry = device.attempt < 3
                message = str(error)
            elif not isinstance(error, Timeout) and _unreachable(error):
                retry = device.attempt < 3
                message = "Нет связи с весами." + (
                    " Повтор через минуту." if retry else ""
                )
            elif isinstance(error, Timeout):
                message = "Идёт запись настроек. Запуск пропущен."
            elif isinstance(error, ValueError):
                message = str(error)
            else:
                message = f"Проверка не пройдена ({type(error).__name__})."
        device.unchanged = 0
        device.failed = status == OutcomeStatus.ERROR
        device.message = message
        outcome = Outcome(key, scale.name, status, f"Автовыгрузка · {names}\n{message}")
        history.record("sync", outcome, target, run_id=run, attempt=device.attempt - 1)
        if status == OutcomeStatus.SUCCESS:
            device.hold = ""
        if retry:
            device.retry = (self.clock() + timedelta(minutes=1)).isoformat()
        else:
            device.pending.clear()
            device.retry = ""
        self.store.save(address, device)
        with self.store.edit() as state:
            state.note(self.clock(), f"{names} · {scale.name}: {message}")

    def _guard(
        self, key: str, rules: list[Rule], device: Device, started: float
    ) -> None:
        now = self.clock()
        state = self.store.read()
        if self.stopping() or state.paused(now):
            raise ValueError("Автовыгрузка приостановлена.")
        current = {
            r.revision
            for r in state.rules.values()
            if r.phase == "on" and key in r.preview
        }
        if (
            current != {r.revision for r in rules}
            or fingerprint(self.storage.read()) != rules[0].config
        ):
            raise ValueError("Настройки изменились. План отменён.")
        if monotonic() - started >= PREPARED_MAX_AGE_SECONDS:
            raise StalePrices("Цены устарели. Нужна новая подготовка.")
        if not any(
            datetime.fromisoformat(end) > now for end in device.pending.values()
        ):
            raise ValueError("Окно выгрузки закончилось.")

    def _sync(
        self,
        key: str,
        scale: Scale,
        device: Device,
        rules: list[Rule],
        products: list[Product],
        data: Snapshot,
        history: History,
        target: str,
        run: str,
        started: float,
    ) -> str | None:
        address = endpoint(scale)
        if set(self.store.unresolved(address)) - set(device.reviewed):
            device.hold = "Нет итога предыдущей записи."
            raise ValueError(device.hold)
        previous, first = _baseline(device, key, rules, data)
        specs = [r.spec for r in rules]
        accepted = sorted(
            (set(device.accepted) | device.pending.keys()) & {r.revision for r in rules}
        )
        warning = price_warning(previous, data, specs)
        missing, deleting = _deletions(device, data, specs)
        if (
            previous == data
            and not first
            and not missing
            and all(
                r.spec.mode == "changes" for r in rules if r.revision in device.pending
            )
        ):
            self._guard(key, rules, device, started)
            return None
        password = self.storage.get_secret(scale.password_env)
        owned = dict(device.owned)

        def begin(records: list[CheckedRecord]) -> None:
            nonlocal warning
            self._guard(key, rules, device, started)
            actual = _confirm_ownership(records, owned)
            warning = price_warning(previous, data, specs, actual)
            device.hold = "Нет подтверждённого итога автовыгрузки."
            self.store.save(address, device)
            history.begin_sync(target, scale.name, run, device.attempt - 1)

        with FileLock(self.directory / "settings.lock", timeout=0):
            self._guard(key, rules, device, started)
            uploaded = upload_scale(
                scale, password, products, batch=scale.batch_upload, before_write=begin
            )
            if uploaded.confirmed != len(products) or not device.hold:
                raise ValueError("Нет подтверждения записи.")
            for plu in deleting:
                self._guard(key, rules, device, started)
                self._delete(scale, password, plu, owned[plu])
                del owned[plu]
        device.confirmed = json.dumps(asdict(data))
        device.accepted = accepted
        device.config = rules[0].config
        device.owned = owned
        device.missing = sorted(missing - deleting)
        device.synced = self.clock().isoformat()
        mode = "пакетный" if scale.batch_upload else "последовательный"
        text = format_upload(uploaded, mode, verify_plu=True, verify_descriptions=True)
        return " ".join(
            filter(
                None,
                (warning, text, f"Удалено ПЛУ: {len(deleting)}." if deleting else ""),
            )
        )

    @staticmethod
    def _delete(scale: Scale, password: str, plu: str, expected: str) -> None:
        with open_scale(scale, password) as client:
            actual = client.read_extended_plu(int(plu))
            if fingerprint(asdict(actual)) != expected:
                raise ValueError("ПЛУ изменён вне программы.")
            client.delete_plu(int(plu))
            if read_matching_plu(client, actual) is not None:
                raise ValueError("Удаление не подтверждено.")
