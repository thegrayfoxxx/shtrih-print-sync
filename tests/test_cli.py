import sys
from types import SimpleNamespace

import pytest

from shtrih_print_sync import cli
from shtrih_print_sync.jobs import ScalePlanOutcome


@pytest.mark.parametrize(
    ("targets", "expected_keys", "code"),
    [([], ["front", "back"], 1), (["front"], ["front"], 0)],
)
def test_cli_plan_uses_only_read_only_planning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    targets: list[str],
    expected_keys: list[str],
    code: int,
) -> None:
    settings = SimpleNamespace(scales={"front": None, "back": None})
    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "plan", *targets])
    monkeypatch.setattr(cli, "load_settings", lambda _path: settings)

    def plan(received, keys, get_secret):
        assert received is settings
        assert keys == expected_keys
        assert get_secret is cli.secret
        return [
            ScalePlanOutcome(key, key, error="Нет связи" if key == "back" else "")
            for key in keys
        ]

    def unexpected_write(*args, **kwargs):
        pytest.fail("The plan command must not use run_scales.")

    monkeypatch.setattr(cli, "plan_scales", plan)
    monkeypatch.setattr(cli, "run_scales", unexpected_write)
    assert cli.main() == code
    output = capsys.readouterr().out
    assert "front — план записи" in output
    assert ("План не построен: Нет связи" in output) == (code == 1)
