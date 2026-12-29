from itertools import product

import pytest

from shtrih_print_sync.application.exchange_session import ExchangeSession
from shtrih_print_sync.application.results import (
    Outcome,
    OutcomeStatus,
    PreparationError,
)
from shtrih_print_sync.domain.catalog import CatalogResult


@pytest.mark.parametrize("age", [599, 600, 601])
def test_retry_matrix_respects_snapshot_and_first_result(age):
    keys = ["a", "b"]

    def clock():
        return now

    for statuses in product(OutcomeStatus, repeat=2):
        now = 0
        session = ExchangeSession(clock)
        assert session.catalog("a") is None
        with pytest.raises(ValueError):
            session.finish_check()
        session.begin(keys)
        assert session.complete(
            {"p": CatalogResult([], [])}, dict.fromkeys(keys, "p"), {}
        )
        assert session.start_upload(keys)
        failed = []
        for key, status in zip(keys, statuses, strict=True):
            assert session.record(Outcome(key, key, status, ""))
            assert not session.record(Outcome(key, key, OutcomeStatus.ERROR, ""))
            if status == OutcomeStatus.ERROR:
                failed.append(key)
        session.finish_upload()
        now = age
        assert session.retry_keys == failed
        assert session.start_upload(failed, retry=True) == (bool(failed) and age < 600)


def test_retry_retains_snapshot_and_other_failures_across_checks():
    now = 5
    session = ExchangeSession(lambda: now)
    keys = ["one", "two", "three", "four"]
    session.begin(keys)
    run = session.upload_run_id
    catalog = CatalogResult([], [])
    assert session.complete({"p": catalog}, dict.fromkeys(keys, "p"), {})
    assert session.start_upload(keys)
    assert not session.record(Outcome("other", "other", OutcomeStatus.ERROR, ""))
    assert not session.start_upload(keys)
    with pytest.raises(ValueError):
        session.begin_check(keys)
    for key, status in zip(
        keys,
        [
            OutcomeStatus.SUCCESS,
            OutcomeStatus.ERROR,
            OutcomeStatus.ERROR,
            OutcomeStatus.UNPROCESSED,
        ],
        strict=True,
    ):
        session.record(Outcome(key, key, status, ""))
    assert not session.record(Outcome("one", "one", OutcomeStatus.ERROR, ""))
    session.finish_upload()
    session.begin_check(["two"])
    session.record(Outcome("two", "two", OutcomeStatus.SUCCESS, ""), check=True)
    assert not session.start_upload(["two"], retry=True)
    session.finish_check()
    assert not session.outcomes["two"].ok
    assert session.eligible(keys, retry=True) == ["two", "three"]
    assert session.eligible([], retry=True) == []
    assert session.pending_retry() == (run, 0)
    assert not session.start_upload(["four"], retry=True)
    assert session.start_upload(["two"], retry=True)
    assert session.catalog("two") is catalog
    session.record(Outcome("two", "two", OutcomeStatus.SUCCESS, ""))
    session.finish_upload()
    assert session.retry_keys == ["three"]
    assert session.pending_retry() == (run, 1)
    now += 600
    assert session.pending_retry() is None
    assert not session.start_upload(["three"], retry=True)
    session.begin(session.snapshot_keys)
    assert session.snapshot_keys == keys and session.upload_run_id != run
    assert session.prepared is None and not session.retry_keys


def test_partial_preparation_cancel_and_missing_profiles():
    session = ExchangeSession()
    with pytest.raises(ValueError):
        session.complete({}, {}, {})
    with pytest.raises(ValueError):
        session.begin(["a", "a"])
    profiles = {"a": "x", "b": "y"}
    session.begin(["a", "b"])
    assert not session.complete(
        {"x": CatalogResult([], ["skip"])}, profiles, {"y": "s"}
    )
    assert session.eligible(["a", "b"]) == ["a"]
    error = session.catalog("b")
    assert isinstance(error, PreparationError) and error.source_id == "s"
    assert not session.start_upload(["a", "b"])
    with pytest.raises(ValueError):
        session.complete({}, profiles, {})
    session.reset()
    assert not session.start_upload(["a"])
    session.begin(["a"])
    assert not session.complete({}, profiles, {})
    assert not session.prepared_keys and not session.start_upload(["a"])


def test_deadline_includes_preparation():
    now = 0
    session = ExchangeSession(lambda: now)
    session.begin(["a"])
    now = 600
    session.complete({"x": CatalogResult([], [])}, {"a": "x"}, {})
    assert session.expired() and not session.start_upload(["a"])


def test_out_of_order_events_do_not_replace_the_active_operation():
    session = ExchangeSession()
    session.begin(["a"])
    with pytest.raises(ValueError):
        session.begin_check(["a"])
    with pytest.raises(ValueError):
        session.finish_upload()
    session.reset()
    session.begin_check(["a"])
    with pytest.raises(ValueError):
        session.complete({}, {"a": "x"}, {})
    session.finish_check()
    assert not session.record(Outcome("a", "a", OutcomeStatus.SUCCESS, ""), check=True)
    assert not session.checks
