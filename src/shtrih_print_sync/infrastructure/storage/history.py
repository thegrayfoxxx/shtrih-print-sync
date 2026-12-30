"""Хранение запусков в SQLite и совместимость со старой схемой."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from ...application.history import JournalEntry, JournalRun, journal_time
from ...application.results import HistoryAction, Outcome, OutcomeStatus

HISTORY_RESULTS = 1000
HISTORY_RUNS = 100


class History:
    @classmethod
    def try_open(cls, path: Path) -> Self | None:
        try:
            return cls(path)
        except sqlite3.Error:
            return None

    def __init__(
        self,
        path: Path,
        *,
        results_limit: int = HISTORY_RESULTS,
        runs_limit: int = HISTORY_RUNS,
    ) -> None:
        self.results_limit = results_limit
        self.runs_limit = runs_limit
        self.path = path
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("""
                CREATE TABLE IF NOT EXISTS results (
                    id INTEGER PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    target TEXT NOT NULL,
                    name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    diagnostics TEXT NOT NULL DEFAULT ''
                )
                """)
            columns = {row[1] for row in database.execute("PRAGMA table_info(results)")}
            if "sync_marker" not in columns:
                # 0 — итог, 1 — нет итога, 2 — предупреждение прочитано.
                database.execute(
                    "ALTER TABLE results ADD COLUMN sync_marker INTEGER NOT NULL DEFAULT 0"
                )
            if "diagnostics" not in columns:
                database.execute(
                    "ALTER TABLE results ADD COLUMN diagnostics TEXT NOT NULL DEFAULT ''"
                )
            if "run_id" not in columns:
                # Legacy rows stay NULL: each becomes a separate one-entry run.
                database.execute("ALTER TABLE results ADD COLUMN run_id TEXT")
            if "attempt" not in columns:
                database.execute(
                    "ALTER TABLE results ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0"
                )
            if "source_title" not in columns:
                database.execute(
                    "ALTER TABLE results "
                    "ADD COLUMN source_title TEXT NOT NULL DEFAULT ''"
                )
            if "assortment_title" not in columns:
                database.execute(
                    "ALTER TABLE results "
                    "ADD COLUMN assortment_title TEXT NOT NULL DEFAULT ''"
                )
            database.execute(
                "CREATE INDEX IF NOT EXISTS results_run_id ON results(run_id)"
            )
            # Старые версии записывали пропуски только в текст результата.
            database.execute(
                """
                UPDATE results SET ok = ?
                WHERE ok = ? AND (
                    (action = 'sync'
                     AND message LIKE 'Подтверждено %, записано % режим). Пропущено товаров: %')
                    OR (action = 'prepare'
                        AND instr(message, char(10) || char(10) || 'Пропущено товаров: ') > 0)
                )
                """,
                (OutcomeStatus.PARTIAL, OutcomeStatus.SUCCESS),
            )

    def begin_sync(self, target: str, name: str, run_id: str, attempt: int) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO results (completed_at, target, name, action, ok, message, "
                "run_id, attempt, sync_marker) VALUES (?, ?, ?, 'sync', ?, ?, ?, ?, 1)",
                (
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    target,
                    name,
                    OutcomeStatus.ERROR,
                    "Итог выгрузки не сохранён. Перед повтором сверьте план и ПЛУ на весах.",
                    run_id,
                    attempt,
                ),
            )

    def pending_syncs(self) -> list[tuple[int, str, str, str, str]]:
        with closing(sqlite3.connect(self.path)) as db:
            return list(
                db.execute(
                    "SELECT id, run_id, completed_at, name, target FROM results "
                    "WHERE sync_marker = 1 ORDER BY id DESC"
                )
            )

    def acknowledge_syncs(self, entries: list[tuple[int, str]]) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany(
                "UPDATE results SET sync_marker = 2 "
                "WHERE id = ? AND run_id = ? AND sync_marker = 1",
                entries,
            )

    def record(
        self,
        action: HistoryAction,
        outcome: Outcome,
        target: str,
        *,
        run_id: str | None = None,
        attempt: int = 0,
        source_title: str = "",
        assortment_title: str = "",
    ) -> None:
        completed_at = datetime.now(UTC).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.path)) as database, database:
            if action == "sync" and run_id is not None:
                database.execute(
                    "DELETE FROM results WHERE sync_marker <> 0 "
                    "AND run_id = ? AND attempt = ? AND target = ?",
                    (run_id, attempt, target),
                )
            database.execute(
                "INSERT INTO results (completed_at, target, name, action, ok, message, "
                "diagnostics, run_id, attempt, source_title, assortment_title) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    completed_at,
                    target,
                    outcome.name,
                    action,
                    int(outcome.status),
                    outcome.message,
                    outcome.diagnostics,
                    run_id,
                    attempt,
                    source_title,
                    assortment_title,
                ),
            )
            self._trim(database)

    def _trim(self, database: sqlite3.Connection) -> None:
        """Удалять только целые запуски, даже если их записи чередуются."""
        boundary = database.execute(
            "SELECT id FROM results ORDER BY id DESC LIMIT 1 OFFSET ?",
            (self.results_limit,),
        ).fetchone()
        if boundary is None:
            return
        (cutoff,) = boundary
        database.execute(
            """
            DELETE FROM results
            WHERE id <= ? AND (
                run_id IS NULL OR run_id NOT IN (
                    SELECT run_id FROM results WHERE (id > ? OR sync_marker <> 0)
                    AND run_id IS NOT NULL
                )
            )
            """,
            (cutoff, cutoff),
        )

    def last_successes(self) -> dict[str, str]:
        latest: dict[str, tuple[datetime, str]] = {}
        with closing(sqlite3.connect(self.path)) as database:
            for target, raw in database.execute(
                "SELECT target, completed_at FROM results WHERE action = 'sync' AND ok = 1"
            ):
                timestamp = journal_time(raw)
                if timestamp is not None and (
                    target not in latest or timestamp > latest[target][0]
                ):
                    latest[target] = timestamp, raw
        return {target: raw for target, (_, raw) in latest.items()}

    def recent(self) -> list[tuple[str, str, str, int, str]]:
        return [
            (date, name, action, ok, message)
            for date, name, action, ok, message, _ in self.recent_detailed()
        ]

    def recent_detailed(self) -> list[tuple[str, str, str, int, str, str]]:
        with closing(sqlite3.connect(self.path)) as database:
            return list(
                database.execute(
                    "SELECT completed_at, name, action, ok, message, diagnostics "
                    "FROM results ORDER BY id DESC LIMIT 100"
                )
            )

    def recent_runs(self) -> list[JournalRun]:
        """Return recent runs, newest activity first, entries in insertion order."""
        with closing(sqlite3.connect(self.path)) as database:
            rows = list(
                database.execute(
                    """
                    WITH run_keys AS (
                        SELECT CASE
                                   WHEN run_id IS NULL THEN 'row:' || id
                                   ELSE 'run:' || run_id
                               END AS run_key,
                               MAX(id) AS last_id
                        FROM results
                        GROUP BY run_key
                        ORDER BY last_id DESC
                        LIMIT ?
                    )
                    SELECT k.run_key, k.last_id, r.completed_at, r.name, r.action,
                           r.ok, r.message, r.diagnostics, r.attempt, r.target,
                           r.source_title, r.assortment_title
                    FROM results AS r
                    JOIN run_keys AS k
                      ON CASE
                             WHEN r.run_id IS NULL THEN 'row:' || r.id
                             ELSE 'run:' || r.run_id
                         END = k.run_key
                    ORDER BY r.id
                    """,
                    (self.runs_limit,),
                )
            )
        grouped: dict[str, tuple[int, list[JournalEntry]]] = {}
        for run_key, last_id, *values in rows:
            grouped.setdefault(run_key, (last_id, []))[1].append(JournalEntry(*values))
        ordered = sorted(grouped.items(), key=lambda item: item[1][0], reverse=True)
        return [
            JournalRun(entries[0].completed_at, tuple(entries), key)
            for key, (_, entries) in ordered
        ]
