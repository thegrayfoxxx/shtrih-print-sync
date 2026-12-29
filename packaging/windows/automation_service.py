"""Отдельная точка входа Windows SCM. Не импортирует Qt и не запускает GUI."""

import os
import sys
from threading import Event

from shtrih_print_sync.infrastructure.automation import Scheduler, utc_now
from shtrih_print_sync.infrastructure.storage.files import data_dir, operation_lock
from shtrih_print_sync.infrastructure.storage.local import LocalSettings

if sys.platform == "win32":
    import servicemanager
    import win32api
    import win32con
    import win32security
    import win32service
    import win32serviceutil

    def identity() -> str:
        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
        )
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        return win32security.ConvertSidToStringSid(sid)

    class AutomationService(win32serviceutil.ServiceFramework):
        _svc_name_ = "ShtrihPrintSyncAutomation"
        _svc_display_name_ = "ШТРИХ-ПРИНТ: автовыгрузка"

        def __init__(self, args):
            super().__init__(args)
            self.stop = Event()

        def SvcStop(self):  # noqa: N802
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=120000)
            self.stop.set()

        def SvcDoRun(self):  # noqa: N802
            owner = identity()
            admins = win32security.CreateWellKnownSid(
                win32security.WinBuiltinAdministratorsSid
            )
            if (
                not owner.startswith("S-1-5-21-")
                or win32security.CheckTokenMembership(0, admins)
                or not os.environ.get("LOCALAPPDATA")
            ):
                raise RuntimeError(
                    "Run as the non-administrator cashier with a loaded profile."
                )
            with operation_lock("scheduler"):
                runner = Scheduler(LocalSettings(data_dir()), stopping=self.stop.is_set)
                while not self.stop.is_set():
                    try:
                        runner.tick()
                    except Exception as error:
                        with runner.store.edit() as state:
                            state.status = f"Ошибка службы: {type(error).__name__}"
                            state.note(utc_now(), state.status)
                        self.stop.wait(30)
                    self.stop.wait(5)
                with runner.store.edit() as state:
                    state.status = "Служба остановлена"
                    state.heartbeat = ""

    if __name__ == "__main__":
        if sys.argv[1:] == ["--self-test"]:
            # Только загрузка библиотек; не открывать настройки и журнал кассы.
            if not identity():
                raise RuntimeError("Cannot identify service account.")
            print(AutomationService._svc_name_)
        elif len(sys.argv) == 3 and sys.argv[1] == "--grant-service-logon":
            account = sys.argv[2]
            if not account.startswith("S-1-5-21-") or account.endswith("-500"):
                raise ValueError("A standard cashier account is required.")
            policy = win32security.LsaOpenPolicy(
                os.environ["COMPUTERNAME"],
                win32security.POLICY_LOOKUP_NAMES | win32security.POLICY_CREATE_ACCOUNT,
            )
            win32security.LsaAddAccountRights(
                policy,
                win32security.ConvertStringSidToSid(account),
                ("SeServiceLogonRight",),
            )
        else:
            servicemanager.Initialize()
            servicemanager.PrepareToHostSingle(AutomationService)
            servicemanager.StartServiceCtrlDispatcher()
