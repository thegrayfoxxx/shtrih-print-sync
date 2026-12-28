import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from shtrih_print_sync.application.results import Outcome, OutcomeStatus
from shtrih_print_sync.local import (
    HISTORY_RESULTS,
    HISTORY_RUNS,
    History,
    HistoryStatus,
    JournalEntry,
    JournalRun,
)

OLD_SCHEMA = """
CREATE TABLE results (
    id INTEGER PRIMARY KEY,
    completed_at TEXT NOT NULL,
    target TEXT NOT NULL,
    name TEXT NOT NULL,
    action TEXT NOT NULL,
    ok INTEGER NOT NULL,
    message TEXT NOT NULL
)
"""


def outcome(
    name: str,
    message: str,
    *,
    ok: bool = True,
    partial: bool = False,
    unprocessed: bool = False,
) -> Outcome:
    return Outcome(
        name.lower(),
        name,
        OutcomeStatus.UNPROCESSED
        if unprocessed
        else OutcomeStatus.PARTIAL
        if partial
        else OutcomeStatus.SUCCESS
        if ok
        else OutcomeStatus.ERROR,
        message,
    )


def count_results(path: Path) -> int:
    with closing(sqlite3.connect(path)) as database:
        return database.execute("SELECT COUNT(*) FROM results").fetchone()[0]


def test_interrupted_sync_survives_migration_trim_and_failed_commit(tmp_path):
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(OLD_SCHEMA)
    history = History(path)
    history.results_limit = 1
    assert not history.pending_syncs()
    history.begin_sync("a", "Весы", "run", 0)
    pending = history.pending_syncs()
    assert len(pending) == 1
    assert "свер" in history.recent()[0][-1]
    assert history.last_successes() == {}
    history.record("check", outcome("Весы", "OK"), "a")
    history.record(
        "sync", outcome("Весы", "Сбой", ok=False), "a", run_id="run", attempt=1
    )
    assert History(path).pending_syncs() == pending
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON results BEGIN SELECT RAISE(ABORT, 'full'); END"
        )
    with pytest.raises(sqlite3.Error):
        history.record("sync", outcome("Весы", "OK"), "a", run_id="run")
    assert history.pending_syncs() == pending
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TRIGGER fail")
    history.record("sync", outcome("Весы", "OK"), "a", run_id="run")
    assert not history.pending_syncs()
    assert "a" in history.last_successes()


def test_old_database_is_migrated_without_guessing_run_grouping(
    tmp_path: Path,
) -> None:
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(OLD_SCHEMA)
        database.executemany(
            "INSERT INTO results (completed_at, target, name, action, ok, message) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    "2026-01-01T01:00:00+00:00",
                    "scale-a",
                    "Весы А",
                    "sync",
                    1,
                    "Подтверждено 1, записано 1 (пакетный режим). Пропущено товаров: 1.",
                ),
                (
                    "2026-01-01T02:00:00+00:00",
                    "scale-b",
                    "Весы Б",
                    "sync",
                    1,
                    "Подтверждено 2, записано 2 (пакетный режим).",
                ),
                (
                    "2026-01-01T03:00:00+00:00",
                    "scale-c",
                    "Весы В",
                    "sync",
                    0,
                    "Ошибка связи.",
                ),
                (
                    "2026-01-01T04:00:00+00:00",
                    "profile",
                    "Ассортимент",
                    "prepare",
                    1,
                    "Подготовлено товаров: 3.\n\nПропущено товаров: 2.",
                ),
            ],
        )

    history = History(path)
    # The migration is idempotent and keeps the reclassified legacy statuses.
    assert History(path).recent_detailed() == history.recent_detailed()

    with closing(sqlite3.connect(path)) as database:
        columns = {row[1] for row in database.execute("PRAGMA table_info(results)")}
    assert {"diagnostics", "run_id", "attempt"} <= columns

    assert history.recent_detailed() == [
        (
            "2026-01-01T04:00:00+00:00",
            "Ассортимент",
            "prepare",
            HistoryStatus.PARTIAL,
            "Подготовлено товаров: 3.\n\nПропущено товаров: 2.",
            "",
        ),
        (
            "2026-01-01T03:00:00+00:00",
            "Весы В",
            "sync",
            HistoryStatus.ERROR,
            "Ошибка связи.",
            "",
        ),
        (
            "2026-01-01T02:00:00+00:00",
            "Весы Б",
            "sync",
            HistoryStatus.SUCCESS,
            "Подтверждено 2, записано 2 (пакетный режим).",
            "",
        ),
        (
            "2026-01-01T01:00:00+00:00",
            "Весы А",
            "sync",
            HistoryStatus.PARTIAL,
            "Подтверждено 1, записано 1 (пакетный режим). Пропущено товаров: 1.",
            "",
        ),
    ]
    assert history.last_successes() == {"scale-b": "2026-01-01T02:00:00+00:00"}

    runs = history.recent_runs()
    assert [len(run.entries) for run in runs] == [1, 1, 1, 1]
    assert [run.started_at for run in runs] == [
        "2026-01-01T04:00:00+00:00",
        "2026-01-01T03:00:00+00:00",
        "2026-01-01T02:00:00+00:00",
        "2026-01-01T01:00:00+00:00",
    ]
    assert [run.entries[0].target for run in runs] == [
        "profile",
        "scale-c",
        "scale-b",
        "scale-a",
    ]
    assert all(run.entries[0].attempt == 0 for run in runs)

    # New grouped rows coexist with legacy singleton rows.
    history.record(
        "prepare", outcome("Весы А", "Подготовлено"), "scale-a", run_id="run-a"
    )
    history.record("sync", outcome("Весы А", "Записано"), "scale-a", run_id="run-a")
    runs = history.recent_runs()
    assert len(runs) == 5
    assert runs[0].entries[0].message == "Подготовлено"
    assert [entry.message for entry in runs[0].entries] == ["Подготовлено", "Записано"]


def test_run_id_and_attempt_survive_interleaved_writes(tmp_path: Path) -> None:
    history = History(tmp_path / "history.sqlite3")
    run_a = "11111111-1111-1111-1111-111111111111"
    run_b = "22222222-2222-2222-2222-222222222222"

    history.record(
        "prepare", outcome("Весы А", "А подготовлено"), "scale-a", run_id=run_a
    )
    history.record(
        "prepare", outcome("Весы Б", "Б подготовлено"), "scale-b", run_id=run_b
    )
    history.record("sync", outcome("Весы А", "А записано"), "scale-a", run_id=run_a)
    history.record("sync", outcome("Весы Б", "Б записано"), "scale-b", run_id=run_b)
    history.record(
        "sync",
        outcome("Весы А", "А записано повторно"),
        "scale-a",
        run_id=run_a,
        attempt=1,
    )

    runs = history.recent_runs()
    assert len(runs) == 2
    newest, older = runs
    assert newest.started_at == newest.entries[0].completed_at
    assert [entry.action for entry in newest.entries] == ["prepare", "sync", "sync"]
    assert [entry.attempt for entry in newest.entries] == [0, 0, 1]
    assert [entry.message for entry in newest.entries] == [
        "А подготовлено",
        "А записано",
        "А записано повторно",
    ]
    assert [entry.target for entry in newest.entries] == ["scale-a"] * 3
    assert [entry.status for entry in newest.entries] == [HistoryStatus.SUCCESS] * 3

    assert [entry.action for entry in older.entries] == ["prepare", "sync"]
    assert [entry.attempt for entry in older.entries] == [0, 0]
    assert [entry.target for entry in older.entries] == ["scale-b"] * 2


def test_rows_without_run_id_are_separate_runs(tmp_path: Path) -> None:
    history = History(tmp_path / "history.sqlite3")
    history.record("sync", outcome("Весы А", "Первая"), "scale-a")
    history.record("sync", outcome("Весы А", "Вторая"), "scale-a", attempt=1)

    runs = history.recent_runs()
    assert len(runs) == 2
    assert [len(run.entries) for run in runs] == [1, 1]
    assert [run.entries[0].message for run in runs] == ["Вторая", "Первая"]
    assert [run.entries[0].attempt for run in runs] == [1, 0]
    assert [run.entries[0].target for run in runs] == ["scale-a", "scale-a"]


def test_recent_runs_are_newest_first_and_limited(tmp_path: Path) -> None:
    history = History(tmp_path / "history.sqlite3")
    for index in range(HISTORY_RUNS + 5):
        history.record(
            "check", outcome(f"Весы {index}", f"Проверка {index}"), f"scale-{index}"
        )

    runs = history.recent_runs()
    assert len(runs) == HISTORY_RUNS
    assert [run.entries[0].target for run in runs] == [
        f"scale-{index}" for index in range(HISTORY_RUNS + 4, 4, -1)
    ]


def test_disk_retention_keeps_the_boundary_run_complete(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    history = History(path)
    run_id = "33333333-3333-3333-3333-333333333333"
    long_run = HISTORY_RESULTS + 5
    for attempt in range(long_run):
        history.record(
            "check",
            outcome("Весы А", f"Проверка {attempt}"),
            "scale-a",
            run_id=run_id,
            attempt=attempt,
        )

    assert count_results(path) == long_run
    runs = history.recent_runs()
    assert len(runs) == 1
    assert len(runs[0].entries) == long_run
    assert [entry.attempt for entry in runs[0].entries] == list(range(long_run))

    for index in range(5):
        history.record("check", outcome("Весы Б", f"Новая {index}"), "scale-b")

    # The retention boundary falls inside the long run, so it is kept whole.
    assert count_results(path) == long_run + 5
    runs = history.recent_runs()
    assert len(runs) == 6
    assert len(runs[-1].entries) == long_run
    assert [entry.attempt for entry in runs[-1].entries] == list(range(long_run))


def test_disk_retention_bounds_ungrouped_results(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    history = History(path)
    for index in range(HISTORY_RESULTS + 25):
        history.record("sync", outcome("Весы", f"Запись {index}"), "scale")

    assert count_results(path) == HISTORY_RESULTS
    assert len(history.recent_detailed()) == 100
    assert history.recent_detailed()[0][4] == f"Запись {HISTORY_RESULTS + 24}"


def test_disk_retention_preserves_interleaved_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("shtrih_print_sync.local.HISTORY_RESULTS", 4)
    history = History(tmp_path / "history.sqlite3")
    history.record("prepare", outcome("Весы", "Подготовка"), "scale", run_id="first")
    history.record("check", outcome("Весы", "Старая проверка"), "scale")
    history.record("sync", outcome("Весы", "Запись"), "scale", run_id="first")
    for index in range(3):
        history.record("check", outcome("Весы", f"Проверка {index}"), "scale")

    *_, upload = history.recent_runs()
    assert [entry.message for entry in upload.entries] == ["Подготовка", "Запись"]
    assert len(history.recent_runs()) == 4


def test_malformed_history_is_rejected_and_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    contents = b"not a database"
    path.write_bytes(contents)

    with pytest.raises(sqlite3.Error):
        History(path)
    assert History.try_open(path) is None
    assert path.read_bytes() == contents


def test_journal_value_objects_are_stable(tmp_path: Path) -> None:
    history = History(tmp_path / "history.sqlite3")
    history.record(
        "prepare", outcome("Весы", "Готово"), "scale", run_id="run", attempt=2
    )

    run = history.recent_runs()[0]
    entry = run.entries[0]
    assert isinstance(run, JournalRun)
    assert isinstance(entry, JournalEntry)
    assert entry.target == "scale"
    assert entry.attempt == 2
    assert run.started_at == entry.completed_at
