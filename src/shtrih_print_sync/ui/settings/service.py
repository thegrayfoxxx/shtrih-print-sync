"""Управление службой из установленного приложения. Пароль остаётся в Windows."""

import os
import sys
from pathlib import Path

from PySide6.QtCore import QProcess, Signal
from PySide6.QtWidgets import QHBoxLayout, QMessageBox, QPushButton, QWidget

from ...infrastructure.storage.automation import AutomationStore
from ..widgets.operator import label

ACTIONS = {
    "Install": "Установить и включить службу",
    "Start": "Запустить службу",
    "Stop": "Остановить службу",
    "Remove": "Удалить службу",
}
STATES = {
    "Absent": ("Не установлена", ("Install",)),
    "Stopped": ("Остановлена", ("Start", "Remove")),
    "Running": ("Работает", ("Stop", "Remove")),
}


def command(action: str, manager: Path) -> str:
    if action not in (*ACTIONS, "Status"):
        raise ValueError("Неизвестная команда службы.")
    script = "$ErrorActionPreference='Stop';"
    if action != "Status":
        path = str(manager).replace("'", "''")
        script += (
            "$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
            f"$p=Start-Process -FilePath '{path}' -Verb RunAs -Wait -PassThru "
            f'-ArgumentList "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /ACTION={action} /OWNER=$sid";'
            "if($p.ExitCode){exit $p.ExitCode};"
        )
    return script + (
        "$s=Get-Service -Name ShtrihPrintSyncAutomation -ErrorAction SilentlyContinue;"
        "if($s){$s.Status.ToString()}else{'Absent'}"
    )


class ServicePanel(QWidget):
    changed = Signal()

    def __init__(self, store: AutomationStore):
        super().__init__()
        self.store = store
        self.manager = Path(sys.executable).with_name(
            "ShtrihPrintSync-ServiceManager.exe"
        )
        self.process = QProcess(self)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._failed)
        self.pending = ""
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.text = label("")
        row.addWidget(self.text, 1)
        self.buttons = {}
        for action, title in ACTIONS.items():
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, a=action: self._request(a))
            button.hide()
            row.addWidget(button)
            self.buttons[action] = button
        self.refresh()

    def refresh(self):
        if self.pending:
            return
        if (
            sys.platform == "win32"
            and getattr(sys, "frozen", False)
            and self.manager.is_file()
        ):
            self._run("Status")
        else:
            self.text.setText(
                "Для управления службой установите программу через ShtrihPrintSync-Setup.exe."
            )

    def _request(self, action: str):
        if self.pending:
            return
        detail = {
            "Install": "Понадобятся права администратора Windows и пароль текущей обычной учётной записи кассира (не ПИН). Ей будет выдано право входа в качестве службы. Запуск — автоматически при загрузке Windows.",
            "Remove": "Расписания и журнал сохранятся. Право входа в качестве службы останется у учётной записи.",
            "Start": "Включённые расписания возобновят работу.",
            "Stop": "Служба дождётся текущей операции. После перезагрузки Windows она запустится снова.",
        }[action]
        if (
            QMessageBox.question(
                self,
                "Автовыгрузка",
                f"{ACTIONS[action]}?\n{detail}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        if action in ("Install", "Remove"):
            try:
                with self.store.edit() as state:
                    if any(r.phase in ("test", "on") for r in state.rules.values()):
                        self.text.setText(
                            "Сначала отключите все расписания и проверки."
                        )
                        return
            except Exception:
                self.text.setText("Не удалось проверить расписания.")
                return
        self._run(action)

    def _run(self, action: str):
        self.pending = action
        self.setEnabled(False)
        self.text.setText(
            "Проверка службы…" if action == "Status" else "Ожидание Windows…"
        )
        system = (
            Path(os.environ["SystemRoot"])
            / "System32/WindowsPowerShell/v1.0/powershell.exe"
        )
        self.process.start(
            str(system),
            [
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                command(action, self.manager),
            ],
        )

    def _failed(self):
        self.pending = ""
        self.setEnabled(True)
        self.text.setText(
            "Ошибка службы. Проверьте права Windows, учётную запись и пароль, затем нажмите «Обновить»."
        )

    def _finished(self, code: int):
        status = (
            bytes(self.process.readAllStandardOutput().data())
            .decode("ascii", "ignore")
            .strip()
        )
        self._show_result(code, status)

    def _show_result(self, code: int, status: str):
        if code or status not in STATES:
            self._failed()
            return
        action, self.pending = self.pending, ""
        self.setEnabled(True)
        title, allowed = STATES[status]
        self.text.setText("Служба: " + title)
        for name, button in self.buttons.items():
            button.setVisible(name in allowed)
        if action != "Status":
            self.changed.emit()
