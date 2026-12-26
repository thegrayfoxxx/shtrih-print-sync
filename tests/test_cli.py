import sys
from types import SimpleNamespace

import pytest

from shtrih_print_sync import cli
from shtrih_print_sync.catalog import CatalogResult, Product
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


def test_cli_preview_selects_source_from_profile(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main_source = SimpleNamespace(
        title="Основная", server="https://main.example", publication="base"
    )
    branch_source = SimpleNamespace(
        title="Филиал", server="https://branch.example", publication="base"
    )
    profile = SimpleNamespace(source_id="branch")
    settings = SimpleNamespace(
        sources={"main": main_source, "branch": branch_source},
        profiles={"retail": profile},
    )
    seen = []

    async def preview(source, received_profile, get_secret):
        seen.append((source, received_profile, get_secret))
        return CatalogResult(
            [Product(1, 21, "Яблоки", 20000)],
            [],
            excluded=("Груши",),
            inactive_exclusions=1,
        )

    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "preview", "retail"])
    monkeypatch.setattr(cli, "load_settings", lambda _path: settings)
    monkeypatch.setattr(cli, "preview_catalog", preview)

    assert cli.main() == 0
    assert seen == [(branch_source, profile, cli.secret)]
    captured = capsys.readouterr()
    assert "Всего: 1" in captured.out
    assert "Исключено вручную: 1\nГруши" in captured.err
    assert "Исключений вне текущего отбора: 1" in captured.err
    assert "Пропущено" not in captured.err


def test_cli_preview_error_names_selected_source(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    branch_source = SimpleNamespace(
        title="Филиал",
        server="https://branch.example",
        publication="base",
        username_env="BRANCH_USER",
        password_env="BRANCH_PASSWORD",
    )
    settings = SimpleNamespace(
        sources={"main": branch_source},
        profiles={"retail": SimpleNamespace(source_id="main")},
    )

    async def preview(source, received_profile, get_secret):
        raise OSError("connection failed")

    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "preview", "retail"])
    monkeypatch.setattr(cli, "load_settings", lambda _path: settings)
    monkeypatch.setattr(cli, "preview_catalog", preview)

    assert cli.main() == 1
    error = capsys.readouterr().err
    assert "Филиал" in error
    assert "branch.example" not in error
    assert "BRANCH_PASSWORD" not in error


@pytest.mark.parametrize(
    ("argv", "source_name", "expected"),
    [
        (["metadata", "Catalog_Goods"], "default", "Catalog_Goods"),
        (
            ["metadata", "--source", "branch", "Catalog_Goods"],
            "branch",
            "Catalog_Goods",
        ),
    ],
)
def test_cli_metadata_selects_source(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    source_name: str,
    expected: str,
) -> None:
    main_source = SimpleNamespace(title="Основная")
    branch_source = SimpleNamespace(title="Филиал")
    sources = (
        {"default": main_source}
        if source_name == "default"
        else {"main": main_source, "branch": branch_source}
    )
    seen = []

    async def metadata(source, entity):
        seen.append((source, entity))

    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", *argv])
    monkeypatch.setattr(
        cli, "load_settings", lambda _path: SimpleNamespace(sources=sources)
    )
    monkeypatch.setattr(cli, "show_metadata", metadata)

    assert cli.main() == 0
    assert seen == [(sources[source_name], expected)]


def test_cli_metadata_requires_source_when_several(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sources = {
        "main": SimpleNamespace(title="Основная"),
        "branch": SimpleNamespace(title="Филиал"),
    }
    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "metadata", "Catalog_Goods"])
    monkeypatch.setattr(
        cli, "load_settings", lambda _path: SimpleNamespace(sources=sources)
    )
    assert cli.main() == 1
    error = capsys.readouterr().err
    assert "несколько источников" in error
    assert "main" in error and "branch" in error
