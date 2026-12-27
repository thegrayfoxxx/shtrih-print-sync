import pytest

from shtrih_print_sync.application.results import Outcome, OutcomeStatus


@pytest.mark.parametrize(
    "code,status,flags",
    [
        (0, OutcomeStatus.ERROR, (False, False, False)),
        (1, OutcomeStatus.SUCCESS, (True, False, False)),
        (2, OutcomeStatus.PARTIAL, (True, True, False)),
        (3, OutcomeStatus.UNPROCESSED, (False, False, True)),
    ],
)
def test_history_codes_and_exchange_flags(code, status, flags):
    result = Outcome("k", "Весы", OutcomeStatus(code), "")
    assert result.status is status
    assert (result.ok, result.partial, result.unprocessed) == flags


@pytest.mark.parametrize("invalid", [True, False, 4, "success", None])
def test_invalid_status_is_rejected(invalid):
    with pytest.raises(TypeError):
        Outcome("k", "Весы", invalid, "")
