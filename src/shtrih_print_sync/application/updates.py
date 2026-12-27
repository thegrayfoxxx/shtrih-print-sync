"""Условия установки обновления независимо от состояния виджетов."""

from dataclasses import dataclass


@dataclass(frozen=True)
class InstallConditions:
    exchanging: bool = False
    awaiting_confirmation: bool = False
    settings_busy: bool = False
    collecting_report: bool = False
    dirty: bool = False
    dialog_open: bool = False
    retry: tuple[str, int] | None = None
    settings_open: bool = False

    def wait_reason(
        self,
        *,
        automatic: bool,
        protect_retry: bool = True,
        confirmed_retry: tuple[str, int] | None = None,
    ) -> str:
        if self.exchanging:
            return "идёт обмен с весами"
        if self.awaiting_confirmation:
            return "выгрузка ждёт подтверждения"
        if self.settings_busy:
            return "выполняется операция в настройках"
        if self.collecting_report:
            return "готовится диагностический отчёт"
        if self.dirty:
            return "в настройках есть несохранённые изменения"
        if self.dialog_open:
            return "открыт диалог"
        if (
            protect_retry
            and self.retry is not None
            and (automatic or self.retry != confirmed_retry)
        ):
            return "доступен повтор выгрузки на весы с ошибками"
        if automatic and self.settings_open:
            return "открыт раздел «Настройки»"
        return ""
