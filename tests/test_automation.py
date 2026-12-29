import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from shtrih_print_sync.application.automation import price_warning, snapshot
from shtrih_print_sync.application.results import Outcome, OutcomeStatus, UploadResult
from shtrih_print_sync.domain.catalog import CatalogResult, Product
from shtrih_print_sync.domain.schedule import Schedule
from shtrih_print_sync.domain.settings import Scale, ScaleGroup, Settings
from shtrih_print_sync.infrastructure import automation
from shtrih_print_sync.infrastructure.automation import Scheduler
from shtrih_print_sync.infrastructure.scales.client import open_scale, read_matching_plu
from shtrih_print_sync.infrastructure.scales.records import (
    CheckedRecord,
    planned_product,
)
from shtrih_print_sync.infrastructure.storage.automation import endpoint, fingerprint
from shtrih_print_sync.infrastructure.storage.history import History
from shtrih_print_sync.infrastructure.storage.local import LocalSettings

START = datetime(2026, 1, 5, 6, 0, tzinfo=UTC)
SCALE = Scale("Касса", "127.0.0.1", 1111, 0, "unused", "fruit")
RULE = Schedule("Утро", "changes", scales=("front",), minutes=1)
APPLE = Product(21001, 21101, "Яблоки", 10000)
PEAR = Product(21002, 21102, "Груши", 20000)


def test_fixed_slots_and_catch_up():
    rule = replace(RULE, mode="fixed", times=(540, 555, 600), days=(0,))
    slot, future = rule.slots(START + timedelta(minutes=8))
    assert slot == ("2026-01-05T09:00", START + timedelta(minutes=15))
    assert future == START + timedelta(minutes=15)
    assert rule.slots(START + timedelta(minutes=30))[0] is None
    assert rule.slots(START + timedelta(days=1)) == (None, START + timedelta(days=7))


def test_overnight_window_belongs_to_start_day():
    rule = replace(RULE, start=23 * 60, end=60, minutes=30, days=(0,))
    now = START + timedelta(hours=15, minutes=44)
    assert rule.slots(now)[0] == ("2026-01-06T00:30", START + timedelta(hours=16))
    assert rule.slots(now + timedelta(minutes=16))[0] is None


def test_dst_does_not_duplicate_fixed_slot():
    rule = replace(RULE, timezone="Europe/Berlin", mode="fixed", times=(150,))
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert rule.slots(first)[0] == ("2026-10-25T02:30", first + timedelta(minutes=15))
    assert rule.slots(first + timedelta(hours=1))[0] is None
    assert rule.slots(datetime(2026, 3, 29, 1, 30, tzinfo=UTC))[0] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"minutes": 0},
        {"minutes": 1441},
        {"days": ()},
        {"scales": ()},
        {"percent": 0},
        {"timezone": "Zone/Missing"},
    ],
)
def test_invalid_rules(changes):
    with pytest.raises(ValueError):
        replace(RULE, **changes)


def test_price_threshold_and_strictest_rule():
    old = snapshot(CatalogResult([APPLE, PEAR], []), SCALE)
    new = snapshot(CatalogResult([PEAR, replace(APPLE, price_kopecks=7000)], []), SCALE)
    warn = replace(RULE, reaction="warn", share=50)
    assert price_warning(old, new, [replace(warn, share=51)]) == ""
    assert "Предупреждение" in price_warning(old, new, [warn])
    with pytest.raises(ValueError, match="переоценка"):
        price_warning(old, new, [warn, RULE])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    settings = Settings(
        {}, {}, {"front": SCALE}, {"all": ScaleGroup("Все", ("front",))}
    )
    raw = {"id": 1}
    storage = LocalSettings(tmp_path)
    monkeypatch.setattr(storage, "read", lambda: raw)
    monkeypatch.setattr(storage, "get_secret", lambda key: "30")
    state = SimpleNamespace(
        now=START,
        settings=settings,
        raw=raw,
        catalog=CatalogResult([APPLE, PEAR], []),
        calls=[],
        reads=[],
    )
    monkeypatch.setattr(automation, "parse_settings", lambda data: settings)

    async def prepare(settings, keys, password):
        state.reads.append(keys)
        return {"fruit": state.catalog}

    monkeypatch.setattr(automation.jobs, "prepare_upload", prepare)
    state.runner = Scheduler(storage, lambda: state.now)
    state.store = state.runner.store

    def activate(rule=RULE):
        state.store.request(rule.name, rule, fingerprint(raw))
        state.runner.tick()
        reviewed = state.store.read().rules[rule.name]
        assert reviewed.phase == "ready", reviewed.report
        state.store.activate(
            rule.name, reviewed.revision, fingerprint(raw), at=state.now
        )

    def tick(seconds=60):
        state.now += timedelta(seconds=seconds)
        state.runner.tick()

    state.activate = activate
    state.tick = tick
    return state


@pytest.fixture
def simulated(shop, monkeypatch):
    monkeypatch.setattr(automation, "plan_scale", lambda *args: ())

    def send(scale, password, products, *, batch, before_write):
        shop.calls.append((scale, batch))
        before_write([CheckedRecord(None, planned_product(p)) for p in products])
        return UploadResult(len(products), len(products))

    monkeypatch.setattr(automation, "upload_scale", send)
    shop.activate()
    assert not shop.calls
    return shop


def test_merge_rules_preserve_device_options_and_skip_unchanged(simulated):
    shop = simulated
    scale = replace(SCALE, batch_upload=True, fast_load=True, udp_read_retries=2)
    shop.settings.scales["front"] = scale
    shop.activate(replace(RULE, name="Группа", scales=(), groups=("all",)))
    shop.tick()
    assert shop.calls == [(scale, True)]
    assert shop.reads[-1] == ["front"]
    shop.tick(0)
    assert len(shop.reads) == 3
    shop.tick()
    assert len(shop.calls) == 1
    assert shop.store.devices()[endpoint(scale)].unchanged == 1
    shop.catalog.products[0] = replace(APPLE, price_kopecks=10001)
    shop.tick()
    assert len(shop.calls) == 2
    assert not History(shop.runner.directory / "history.sqlite3").pending_syncs()


def test_settings_change_disables_rule(simulated):
    simulated.raw["id"] = 2
    simulated.tick()
    assert not simulated.calls
    assert simulated.store.read().rules[RULE.name].phase == "off"


def test_busy_exchange_does_not_consume_slot(simulated):
    with automation.operation_lock("exchange"):
        simulated.tick()
        assert not simulated.calls
    simulated.tick(0)
    assert len(simulated.calls) == 1
    simulated.runner = Scheduler(simulated.runner.storage, lambda: simulated.now)
    simulated.tick(0)
    assert len(simulated.calls) == 1


def test_schedule_disabled_during_preflight_cannot_write(simulated, monkeypatch):
    def send(*args, before_write, **kwargs):
        simulated.store.disable(RULE.name)
        before_write([])
        pytest.fail("Запись после отключения расписания")

    monkeypatch.setattr(automation, "upload_scale", send)
    simulated.tick()
    device = simulated.store.devices()[endpoint(SCALE)]
    assert not device.hold and not device.synced
    assert "отменён" in device.message


def test_never_upload_stale_prices(simulated, monkeypatch):
    simulated.activate(replace(RULE, mode="fixed", times=(541,)))
    clock = iter((0, 600, 660, 661, 662))
    monkeypatch.setattr(automation, "monotonic", lambda: next(clock))
    simulated.tick()
    assert not simulated.calls
    assert "устарели" in simulated.store.devices()[endpoint(SCALE)].message
    assert simulated.store.devices()[endpoint(SCALE)].failed
    simulated.tick()
    assert len(simulated.calls) == 1
    assert not simulated.store.devices()[endpoint(SCALE)].failed


def test_conflicting_deletion_policies_preserve_plu(simulated, monkeypatch):
    simulated.activate(replace(RULE, name="Удаление", delete_missing=True))
    monkeypatch.setattr(
        Scheduler, "_delete", lambda *args: pytest.fail("Нельзя удалять")
    )
    simulated.tick()
    simulated.catalog.products.remove(APPLE)
    simulated.tick()
    simulated.tick()
    assert not simulated.store.devices()[endpoint(SCALE)].missing


def test_new_revision_requires_two_fresh_absence_checks(simulated, monkeypatch):
    rule = replace(RULE, delete_missing=True)
    simulated.activate(rule)
    deleted = []
    monkeypatch.setattr(Scheduler, "_delete", lambda *args: deleted.append(args[-2]))
    simulated.tick()
    simulated.catalog.products.remove(APPLE)
    simulated.tick()
    simulated.activate(rule)
    simulated.tick()
    assert not deleted
    simulated.tick()
    assert deleted == [str(APPLE.plu)]


def test_preflight_names_skipped_group_members(simulated):
    simulated.settings.scale_groups["all"] = ScaleGroup("Все", ("front", "disabled"))
    simulated.activate(replace(RULE, scales=(), groups=("all",)))
    assert "disabled" in simulated.store.read().rules[RULE.name].report


def test_mass_change_stops_until_manual_success(simulated):
    simulated.tick()
    simulated.catalog.products[0] = replace(APPLE, price_kopecks=5000)
    simulated.tick()
    assert len(simulated.calls) == 1
    device = simulated.store.manual_start(SCALE)
    assert device is not None
    simulated.store.manual_success(device, SCALE, simulated.catalog)
    simulated.tick()
    assert len(simulated.calls) == 1
    assert "нет" in simulated.store.devices()[endpoint(SCALE)].message


def test_different_intervals_share_one_profile_read(simulated):
    simulated.settings.scales["second"] = replace(SCALE, port=1112)
    simulated.activate(replace(RULE, name="Вторые", scales=("second",), minutes=3))
    simulated.tick()
    simulated.tick()
    simulated.tick()
    assert simulated.reads[-3:] == [["front"], ["front"], ["front", "second"]]
    assert [scale.port for scale, _ in simulated.calls] == [1111, 1112]


def test_unknown_after_crash_before_history_commit(simulated, monkeypatch):
    def interrupted(*args, **kwargs):
        raise RuntimeError("disk")

    monkeypatch.setattr(History, "record", interrupted)
    with pytest.raises(RuntimeError, match="disk"):
        simulated.tick()
    assert simulated.store.devices()[endpoint(SCALE)].hold
    simulated.tick()
    assert len(simulated.calls) == 1


def test_pause_persists_across_restart(simulated):
    with pytest.raises(ValueError):
        simulated.store.pause(30, admin=False)
    with simulated.store.edit() as state:
        state.cashier = True
    simulated.store.pause(30, admin=False)
    simulated.runner = Scheduler(simulated.runner.storage, lambda: simulated.now)
    simulated.tick()
    assert not simulated.calls
    simulated.store.pause(0, admin=True)
    simulated.tick()
    assert len(simulated.calls) == 1


def test_retry_is_limited_before_first_write(simulated, monkeypatch):
    def offline(*args, **kwargs):
        simulated.calls.append(simulated.now)
        raise TimeoutError

    monkeypatch.setattr(automation, "upload_scale", offline)
    for seconds in (60, 59, 1, 60, 0):
        simulated.tick(seconds)
    assert simulated.calls == [START + timedelta(minutes=m) for m in (1, 2, 3)]
    assert not simulated.store.devices()[endpoint(SCALE)].pending


def test_interrupted_write_holds_all_rules_after_restart(simulated, monkeypatch):
    def interrupted(*args, before_write, **kwargs):
        before_write([])
        simulated.calls.append("sent")
        raise TimeoutError

    monkeypatch.setattr(automation, "upload_scale", interrupted)
    simulated.tick()
    simulated.runner = Scheduler(simulated.runner.storage, lambda: simulated.now)
    simulated.activate(replace(RULE, name="Другое"))
    simulated.tick()
    assert simulated.calls == ["sent"]
    assert simulated.store.devices()[endpoint(SCALE)].hold
    simulated.store.resolve(endpoint(SCALE), simulated.settings)
    assert all(r.phase == "off" for r in simulated.store.read().rules.values())


def test_review_only_disables_related_rules(simulated):
    simulated.settings.scales["second"] = replace(SCALE, port=1112)
    simulated.activate(replace(RULE, name="Другие", scales=("second",)))
    simulated.tick()
    simulated.store.manual_start(SCALE)
    simulated.store.resolve(endpoint(SCALE), simulated.settings)
    rules = simulated.store.read().rules
    assert rules[RULE.name].phase == "off"
    assert rules["Другие"].phase == "on"


def test_new_revision_requires_matching_preview_even_after_prior_upload(simulated):
    simulated.tick()
    simulated.activate()
    simulated.catalog.products[0] = replace(APPLE, price_kopecks=10001)
    simulated.tick()
    assert len(simulated.calls) == 1
    assert "после проверки" in simulated.store.devices()[endpoint(SCALE)].message


def test_read_warning_is_not_permission_to_write(simulated):
    history = History(simulated.runner.directory / "history.sqlite3", results_limit=1)
    history.begin_sync("old@127.0.0.1:1111", "Касса", "old", 0)
    history.acknowledge_syncs([(history.pending_syncs()[0][0], "old")])
    history.record(
        "check", Outcome("other", "Другие", OutcomeStatus.SUCCESS, "OK"), "other"
    )
    simulated.tick()
    assert not simulated.calls
    assert simulated.store.devices()[endpoint(SCALE)].hold


@pytest.mark.parametrize(
    "result",
    [
        CatalogResult([], []),
        CatalogResult([APPLE], ["Ошибка"]),
        CatalogResult([replace(APPLE, price_kopecks=0)], []),
    ],
)
def test_block_incomplete_data(simulated, result):
    simulated.catalog = result
    simulated.tick()
    assert not simulated.calls


@pytest.mark.udp
@pytest.mark.skipif(
    "SHTRIH_TEST_EMULATOR_PORT" not in os.environ,
    reason="Requires a fresh loopback emulator",
)
def test_scheduled_upload_and_single_delete_on_loopback(shop):
    scale = replace(
        SCALE, port=int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]), batch_upload=True
    )
    shop.settings.scales["front"] = scale
    shop.activate(replace(RULE, delete_missing=True))
    shop.tick()
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(APPLE.plu).price_minor == APPLE.price_kopecks
    shop.catalog.products.remove(APPLE)
    shop.tick()
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(APPLE.plu).item_code == APPLE.code
    shop.tick()
    device = shop.store.devices()[endpoint(scale)]
    assert not device.hold, device.message
    with open_scale(scale, "30") as client:
        assert read_matching_plu(client, planned_product(APPLE)) is None
        assert client.read_extended_plu(PEAR.plu).item_code == PEAR.code
    shop.catalog.products.append(APPLE)
    shop.tick()
    shop.catalog.products.remove(APPLE)
    shop.tick()
    with open_scale(scale, "30") as client:
        original = client.read_extended_plu(APPLE.plu)
        other = replace(original, name="Изменено вручную")
        client.write_extended_plu(other)
    shop.tick()
    assert shop.store.devices()[endpoint(scale)].hold
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(APPLE.plu) == other
