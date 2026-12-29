"""Окно и журнал в отдельном процессе Qt без доступа к системному буферу."""

import argparse
import gc
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from weakref import ref

from scripts.measurements import environment, memory, summary


def measure_report(journal, target, wait):
    start = perf_counter()
    journal.copy_report.click()
    feedback = perf_counter()
    gap = feedback - start
    last = feedback
    while journal.report_busy:
        wait(5)
        now = perf_counter()
        gap = max(gap, now - last)
        last = now
        if now - start > 30:
            raise TimeoutError("Журнал не завершил сборку отчёта")
    if not target.is_file() or target.stat().st_size < 6 * 1024 * 1024:
        raise RuntimeError(journal.report_status.text())
    target.unlink()
    return {
        "report_feedback_ms": (feedback - start) * 1000,
        "report_ms": (last - start) * 1000,
        "event_gap_ms": gap * 1000,
    }


def run(root, samples=30, *, no_report=False):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import pytest

    started = perf_counter()
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog

    from shtrih_print_sync.application.results import Outcome, OutcomeStatus
    from shtrih_print_sync.gui import initialize_style
    from shtrih_print_sync.infrastructure.storage.history import History
    from shtrih_print_sync.infrastructure.storage.local import LocalSettings
    from shtrih_print_sync.ui import journal
    from shtrih_print_sync.ui.window import OperatorWindow

    app = QApplication([])
    if app.platformName() != "offscreen":
        raise RuntimeError("Нужен изолированный буфер Qt offscreen")
    initialize_style(app)
    history = History(root / "test.sqlite3")
    storage = LocalSettings(root)

    def show():
        window = OperatorWindow(storage, history)
        window.show()
        app.processEvents()
        return window

    window = show()
    cold = (perf_counter() - started) * 1000
    window.discard_and_close()
    window.deleteLater()
    QTest.qWait(5)
    del window
    text = "" if no_report else "А" * (3 * 1024 * 1024)
    history.record(
        "check", Outcome("demo", "Весы", OutcomeStatus.SUCCESS, "OK", text), "demo"
    )
    target = root / "report.txt"
    times = []
    checkpoints = {}
    windows = []
    retained = {}
    stages = {}

    def timed(name, operation):
        def measure(*args, **kwargs):
            begin = perf_counter()
            try:
                return operation(*args, **kwargs)
            finally:
                stages[name] = (perf_counter() - begin) * 1000

        return measure

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(History, "recent_runs", timed("history_ms", History.recent_runs))
        patch.setattr(
            journal, "_build_report", timed("build_ms", journal._build_report)
        )
        patch.setattr(journal, "_save_report", timed("save_ms", journal._save_report))
        patch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
        for index in range(samples + 1):
            stages.clear()
            start = perf_counter()
            window = show()
            ready = perf_counter()
            windows.append(ref(window))
            window.exchange.write_summary = "Демонстрационная сводка"
            window.exchange.show_write_summary()
            app.processEvents()
            window.exchange.details_dialog.reject()
            window.navigate(1)
            metrics = {"window_ms": (ready - start) * 1000}
            if not no_report:
                metrics.update(measure_report(window.journal, target, QTest.qWait))
            metrics.update(stages)
            window.discard_and_close()
            window.deleteLater()
            del window
            QTest.qWait(5)
            if index % 5 == 0 or index == samples:
                checkpoints[index] = memory()
                retained[index] = sum(w() is not None for w in windows)
            if index:
                times.append(metrics)
    before_gc = memory()
    gc.collect()
    QTest.qWait(5)
    return {
        **environment(),
        "no_report": no_report,
        "before_gc": before_gc,
        "windows_after_close": retained,
        "windows_after_gc": sum(w() is not None for w in windows),
        "cold_ms": round(cold, 3),
        "after_close": checkpoints,
        "samples": len(times),
        "metrics": {key: summary([item[key] for item in times]) for key in times[0]},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--no-report", action="store_true")
    args = parser.parse_args()
    if args.samples < 5:
        parser.error("Нужно минимум пять замеров.")
    with TemporaryDirectory() as tmp:
        print(json.dumps(run(Path(tmp), **vars(args)), sort_keys=True))
