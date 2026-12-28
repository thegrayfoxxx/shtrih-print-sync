from shtrih_print_sync.application.exchange import run_scales
from shtrih_print_sync.application.history import JournalEntry, JournalRun, run_summary
from shtrih_print_sync.application.results import (
    Outcome,
    OutcomeStatus,
    PreparationError,
    ScalePlanOutcome,
)
from shtrih_print_sync.application.write_plan import ComparisonError, plan_device
from shtrih_print_sync.domain.catalog import CatalogResult
from shtrih_print_sync.domain.settings import Scale, Settings


def test_stop_is_latched_after_first_device():
    keys = ["first", "second", "third"]
    scales = {
        key: Scale(key, "localhost", port, 0, "password", "profile")
        for port, key in enumerate(keys, 1111)
    }
    results = []
    calls = []
    catalog = CatalogResult([], [])

    def operate(key, scale, prepared, progress):
        assert prepared is catalog
        calls.append(key)
        return Outcome(key, scale.name, OutcomeStatus.SUCCESS, "")

    stop = iter([False, True])
    run_scales(
        Settings({}, {}, scales),
        keys,
        "sync",
        {"profile": catalog},
        operate=operate,
        on_progress=lambda _: None,
        on_result=results.append,
        stop_requested=lambda: next(stop),
    )
    assert calls == ["first"]
    assert [r.key for r in results] == keys
    assert [r.status for r in results] == [
        OutcomeStatus.SUCCESS,
        OutcomeStatus.UNPROCESSED,
        OutcomeStatus.UNPROCESSED,
    ]


def test_plan_never_compares_missing_or_failed_profiles():
    plan = ScalePlanOutcome("w", "Весы")
    calls = []

    def compare(result):
        calls.append(result)
        return ComparisonError("Сравнение недоступно")

    failure = PreparationError("source", "s", "p", "Нет источника")
    assert not plan_device(plan, failure, compare).ok
    assert not plan_device(plan, None, compare).ok
    assert not calls
    catalog = CatalogResult([], ["Без цены"])
    result = plan_device(plan, catalog, compare)
    assert calls == [catalog]
    assert not result.ok and result.skipped == ("Без цены",)


def test_retry_replaces_only_its_device_and_retains_preparation_error():
    def entry(target, action, status, attempt=0):
        return JournalEntry("", "Весы", action, status, "", "", attempt, target)

    first = entry("a", "sync", OutcomeStatus.SUCCESS)
    failed = entry("b", "sync", OutcomeStatus.ERROR)
    retry = entry("b", "sync", OutcomeStatus.SUCCESS, 1)
    missing = entry("c", "prepare", OutcomeStatus.ERROR)
    summary = run_summary(JournalRun("", (missing, first, failed, retry)))
    assert summary.effective == (missing, first, retry)
    assert summary.status is OutcomeStatus.ERROR
