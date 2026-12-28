"""Окно и журнал в отдельном процессе Qt без доступа к системному буферу."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from scripts.measurements import environment, memory, summary


def run(root):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import pytest

    started = perf_counter()
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog

    from shtrih_print_sync.application.results import Outcome, OutcomeStatus
    from shtrih_print_sync.gui import OperatorWindow, initialize_style
    from shtrih_print_sync.local import History, LocalSettings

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
    text = "А" * (3 * 1024 * 1024)
    history.record(
        "check", Outcome("demo", "Весы", OutcomeStatus.SUCCESS, "OK", text), "demo"
    )
    target = root / "report.txt"
    times = []
    checkpoints = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
        for index in range(31):
            start = perf_counter()
            window = show()
            ready = perf_counter()
            window.exchange.write_summary = "Демонстрационная сводка"
            window.exchange.show_write_summary()
            app.processEvents()
            window.exchange.details_dialog.reject()
            window.navigate(1)
            journal = window.journal
            report_start = perf_counter()
            journal.copy_report.click()
            feedback = perf_counter()
            gap = feedback - report_start
            last = feedback
            while journal.report_busy:
                QTest.qWait(5)
                now = perf_counter()
                gap = max(gap, now - last)
                last = now
                if now - report_start > 30:
                    raise TimeoutError("Журнал не завершил сборку отчёта")
            if not target.is_file() or target.stat().st_size < 6 * 1024 * 1024:
                raise RuntimeError(journal.report_status.text())
            target.unlink()
            window.discard_and_close()
            window.deleteLater()
            del journal, window
            QTest.qWait(5)
            if index % 5 == 0:
                checkpoints[index] = memory()
            if index == 0:
                continue
            times.append(
                {
                    "window_ms": (ready - start) * 1000,
                    "report_feedback_ms": (feedback - report_start) * 1000,
                    "report_ms": (last - report_start) * 1000,
                    "event_gap_ms": gap * 1000,
                }
            )
    return {
        **environment(),
        "cold_ms": round(cold, 3),
        "after_close": checkpoints,
        "samples": len(times),
        "metrics": {key: summary([item[key] for item in times]) for key in times[0]},
    }


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(run(Path(tmp)), sort_keys=True))
