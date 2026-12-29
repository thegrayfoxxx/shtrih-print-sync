import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from shtrih_print_sync import cli
from shtrih_print_sync.application.results import (
    Outcome,
    OutcomeStatus,
    ScalePlanOutcome,
    UploadResult,
    WritePlanEntry,
)
from shtrih_print_sync.domain.catalog import CatalogIssue, CatalogResult, Product
from shtrih_print_sync.infrastructure import jobs


@pytest.mark.parametrize(
    "statuses, expected",
    [
        (["ok"], 0),
        (["partial"], 3),
        (["partial", "ok"], 3),
        (["error", "partial"], 1),
        (["partial", "error"], 1),
        (["error"], 1),
    ],
)
@pytest.mark.parametrize("strict", [False, True])
def test_sync_exit_codes(monkeypatch, capsys, statuses, expected, strict):
    settings = SimpleNamespace(scales=dict.fromkeys(map(str, range(len(statuses)))))
    monkeypatch.setattr(cli, "load_settings", lambda _: settings)
    monkeypatch.setattr(
        sys, "argv", ["shtrih-print-sync", "sync"] + (["--strict"] if strict else [])
    )

    def run(settings, keys, action, secret, progress, result, **kwargs):
        assert action == "sync"
        for key, status in zip(keys, statuses, strict=True):
            result(
                Outcome(
                    key,
                    key,
                    OutcomeStatus.SUCCESS
                    if status == "ok"
                    else OutcomeStatus[status.upper()],
                    status,
                )
            )

    monkeypatch.setattr(cli, "run_scales", run)
    assert cli.main() == (0 if expected == 3 and not strict else expected)
    output = capsys.readouterr()
    assert ("error" in output.err) == ("error" in statuses)
    assert "error" not in output.out


@pytest.mark.parametrize("command", ["preview", "plan"])
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("skipped", [False, True])
def test_catalog_exit_codes_and_warning_channel(
    monkeypatch, capsys, command, strict, skipped
):
    settings = SimpleNamespace(
        scales={"front": None},
        profiles={"retail": SimpleNamespace(source_id="shop")},
        sources={"shop": SimpleNamespace(title="Магазин")},
    )
    target = "retail" if command == "preview" else "front"
    monkeypatch.setattr(
        sys,
        "argv",
        ["shtrih-print-sync", *(["--strict"] if strict else []), command, target],
    )
    monkeypatch.setattr(cli, "load_settings", lambda _: settings)
    warning = CatalogIssue(
        "name_shortened", "Название", "Сокращено", "Сыр", action="warning"
    )
    omissions = ["Нет цены"] if skipped else []
    product = Product(1, 21, "Яблоки", 20000)

    async def preview(*args):
        return CatalogResult(
            [product], omissions, excluded=("Груши",), issues=(warning,)
        )

    plan = ScalePlanOutcome(
        "front",
        "Весы",
        skipped=tuple(omissions),
        excluded=("Груши",),
        issues=(warning,),
    )
    monkeypatch.setattr(cli, "preview_catalog", preview)
    monkeypatch.setattr(cli, "plan_scales", lambda *_: [plan])
    assert cli.main() == (3 if strict and skipped else 0)
    output = capsys.readouterr()
    assert output.err.count("Сокращено") == 1
    assert "Сокращено" not in output.out
    if command == "preview":
        assert (
            output.out
            == "ПЛУ\tКод\tЦена за кг\tНазвание\n1\t21\t200.00\tЯблоки\nВсего: 1\n"
        )


def test_strict_plan_conflict_overrides_skips(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "plan", "--strict"])
    monkeypatch.setattr(
        cli, "load_settings", lambda _: SimpleNamespace(scales={"front": None})
    )
    entry = WritePlanEntry(Product(1, 2, "Сыр", 123), "conflict")
    result = ScalePlanOutcome("front", "Весы", entries=(entry,), skipped=("Нет цены",))
    monkeypatch.setattr(cli, "plan_scales", lambda *_: [result])
    assert cli.main() == 1


def test_unexpected_cli_error_hides_payload(monkeypatch, capsys):
    def fail(*args):
        raise RuntimeError("PRIVATE")

    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "check"])
    monkeypatch.setattr(cli, "run", fail)
    assert cli.main() == 1
    text = capsys.readouterr().err
    assert "RuntimeError" in text and "PRIVATE" not in text


def test_example_config_loads_without_connections():
    settings = cli.load_settings(
        Path(__file__).resolve().parents[1] / "config.example.toml"
    )
    assert list(settings.scales) == ["counter"]
    assert settings.scales["counter"].profile == "retail"


def test_cli_warns_about_disabled_scale_without_contacting_it(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "config.toml"
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    path.write_text(
        example.read_text(encoding="utf-8") + "\n[scales.archive]\nenabled = false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv", ["shtrih-print-sync", "--config", str(path), "check"]
    )
    checked = []
    monkeypatch.setattr(
        cli, "run_scales", lambda settings, keys, *args, **kwargs: checked.extend(keys)
    )
    assert cli.main() == 0
    assert checked == ["counter"]
    assert "archive: Весы отключены" in capsys.readouterr().err


def test_strict_busy_exchange_returns_error(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "sync", "--strict"])
    monkeypatch.setattr(
        cli, "load_settings", lambda _: SimpleNamespace(scales={"front": None})
    )

    def busy(_):
        raise cli.Timeout("exchange")

    monkeypatch.setattr(jobs, "operation_lock", busy)
    monkeypatch.setattr(jobs, "data_dir", lambda: Path("."))
    assert cli.main() == 1
    assert "уже выполняется" in capsys.readouterr().err


def test_cli_interrupt_and_argument_error(monkeypatch):
    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "load_settings", interrupt)
    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "--strict", "sync"])
    assert cli.main() == 130
    monkeypatch.setattr(sys, "argv", ["shtrih-print-sync", "preview", "--strict"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


@pytest.mark.parametrize("command", ["sync", "check"])
def test_strict_real_jobs_with_fake_scale(tmp_path, monkeypatch, capsys, command):
    config = Path(__file__).resolve().parents[1] / "config.example.toml"
    monkeypatch.setattr(
        sys,
        "argv",
        ["shtrih-print-sync", "--config", str(config), "--strict", command, "counter"],
    )
    monkeypatch.setattr(cli, "secret", lambda _: "30")
    monkeypatch.setattr(jobs, "operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(jobs, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(jobs, "check_scale", lambda *args, **kwargs: 100)
    written = []

    async def prepare(*args, **kwargs):
        assert command == "sync"
        issue = CatalogIssue(
            "name_shortened", "Название", "Сокращено", "Сыр", action="warning"
        )
        return {
            "retail": CatalogResult(
                [Product(1, 21, "Сыр", 20000)], ["Нет цены"], issues=(issue,)
            )
        }

    def upload(scale, password, products, **kwargs):
        written.extend(products)
        return UploadResult(confirmed=1, written=1)

    monkeypatch.setattr(jobs, "prepare_upload", prepare)
    monkeypatch.setattr(jobs, "upload_scale", upload)
    monkeypatch.setattr(jobs, "upload_scale_batch", upload)
    assert cli.main() == (3 if command == "sync" else 0)
    output = capsys.readouterr()
    assert "Сокращено" not in output.out
    if command == "sync":
        assert output.err.count("Сокращено") == 1
        assert "Совпало: 0. Записано и сверено: 1. Принято без сверки: 0." in output.out
        assert written == [Product(1, 21, "Сыр", 20000)]
    else:
        assert not output.err and not written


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
        (["--strict", "metadata", "Catalog_Goods"], "default", "Catalog_Goods"),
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
