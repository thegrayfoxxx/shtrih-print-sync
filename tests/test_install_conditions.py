import pytest

from shtrih_print_sync.application.updates import InstallConditions


@pytest.mark.parametrize(
    "conditions,reason",
    [
        (InstallConditions(exchanging=True), "обмен"),
        (InstallConditions(awaiting_confirmation=True), "подтверждения"),
        (InstallConditions(settings_busy=True), "операция"),
        (InstallConditions(collecting_report=True), "отчёт"),
        (InstallConditions(dirty=True), "несохранённые"),
        (InstallConditions(dialog_open=True), "диалог"),
    ],
)
def test_installation_waits_in_both_modes(conditions, reason):
    for automatic in (True, False):
        assert reason in conditions.wait_reason(automatic=automatic)


def test_confirmation_only_applies_to_one_manual_attempt():
    pending = InstallConditions(retry=("run", 2), settings_open=True)
    assert not pending.wait_reason(automatic=False, confirmed_retry=("run", 2))
    assert "повтор" in pending.wait_reason(automatic=False, confirmed_retry=("run", 1))
    assert "повтор" in pending.wait_reason(automatic=True, confirmed_retry=("run", 2))
    assert "Настройки" in pending.wait_reason(automatic=True, protect_retry=False)
