import os
from dataclasses import replace
from pathlib import Path

import pytest

from shtrih_print_sync.application.results import Outcome, ScaleProgress, UploadResult
from shtrih_print_sync.domain.catalog import CatalogResult, Product
from shtrih_print_sync.domain.settings import Scale, ScaleTransport, Settings, Source
from shtrih_print_sync.infrastructure.diagnostics.settings import (
    LogSettings,
    save_log_settings,
)
from shtrih_print_sync.infrastructure.diagnostics.trace import Trace, resolve_report
from shtrih_print_sync.infrastructure.jobs import run_scales
from shtrih_print_sync.infrastructure.scales.client import (
    ScaleError,
    check_scale,
    open_scale,
)
from shtrih_print_sync.infrastructure.scales.preflight import plan_scale
from shtrih_print_sync.infrastructure.scales.upload import (
    upload_scale,
    upload_scale_batch,
)

requires_emulator = pytest.mark.skipif(
    "SHTRIH_TEST_EMULATOR_PORT" not in os.environ,
    reason="Requires a fresh loopback emulator",
)
emulator_transports = pytest.mark.parametrize(
    "transport",
    [
        pytest.param(ScaleTransport.UDP, marks=pytest.mark.udp),
        pytest.param(
            ScaleTransport.DRIVER,
            marks=pytest.mark.skipif(
                os.name != "nt" or os.environ.get("SHTRIH_TEST_DRIVER") != "1",
                reason="Requires the official Windows driver",
            ),
        ),
    ],
)


@requires_emulator
@emulator_transports
def test_exchange_with_emulator(transport: ScaleTransport) -> None:
    scale = Scale(
        "Эмулятор",
        "127.0.0.1",
        int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]),
        int(os.environ.get("SHTRIH_TEST_LOCAL_PORT", "0")),
        "unused",
        "retail",
        transport,
    )
    assert check_scale(scale, "30") > 2
    apples = Product(1, 1234, "Яблоки", 12990)
    oranges = Product(2, 2345, "Апельсины красные сицилийские отборные", 18905)
    assert upload_scale(scale, "30", [apples, oranges]).confirmed == 2
    assert upload_scale(scale, "30", [apples, oranges]) == UploadResult(2, 0)
    cheaper = Product(1, 1234, "Яблоки", 11990)
    collision = Product(2, 9999, "Мандарины", 10990)
    with pytest.raises(ScaleError, match="занят другим товаром"):
        upload_scale(scale, "30", [cheaper, collision])
    with pytest.raises(ScaleError, match="уже используется в ПЛУ"):
        upload_scale(scale, "30", [cheaper, Product(3, 2345, oranges.name, 18905)])
    relaxed = replace(scale, verify_item_code=False)
    duplicate = Product(3, oranges.code, oranges.name, oranges.price_kopecks)
    assert plan_scale(relaxed, "30", [duplicate])[0].status == "new"
    assert plan_scale(relaxed, "30", [collision])[0].status == "conflict"
    plan = plan_scale(
        replace(scale, fast_load=True, batch_upload=True),
        "30",
        [cheaper, collision, Product(3, 3456, "Груши", 9890)],
    )
    assert [entry.status for entry in plan] == ["changed", "conflict", "new"]
    assert plan[0].previous_price == apples.price_kopecks
    (still_new,) = plan_scale(scale, "30", [plan[2].product])
    assert still_new.status == "new"
    with open_scale(scale, "30") as client:
        assert not client.read_mode().mode_flags & (1 << 14)
    assert upload_scale(scale, "30", [apples, oranges]) == UploadResult(2, 0)
    assert upload_scale(scale, "30", [cheaper]) == UploadResult(1, 1)

    with open_scale(scale, "30") as client:
        existing = replace(
            client.read_extended_plu(apples.plu),
            tare_grams=150,
            shelf_life_days=3,
            group_code_or_date=42,
            barcode_format=2,
        )
        client.write_extended_plu(existing)

    assert upload_scale(scale, "30", [apples]) == UploadResult(1, 1)
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(apples.plu) == replace(
            existing, price_minor=apples.price_kopecks
        )


@requires_emulator
@emulator_transports
def test_batch_upload_multiple_blocks_on_emulator(transport: ScaleTransport) -> None:
    scale = Scale(
        "Эмулятор",
        "127.0.0.1",
        int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]),
        int(os.environ.get("SHTRIH_TEST_LOCAL_PORT", "0")),
        "unused",
        "retail",
        transport,
    )
    first = 100 if transport is ScaleTransport.UDP else 200
    products = [
        Product(plu, 1000 + plu, f"Товар {plu}", 10000 + plu)
        for plu in range(first, first + 8)
    ]

    assert upload_scale_batch(scale, "30", products) == UploadResult(8, 8)
    assert upload_scale_batch(scale, "30", products) == UploadResult(8, 0)
    fast_scale = replace(scale, fast_load=True)
    one_changed, *unchanged = products
    changed = replace(one_changed, price_kopecks=12345)
    assert upload_scale_batch(fast_scale, "30", [changed, *unchanged]) == UploadResult(
        8, 1
    )
    with open_scale(scale, "30") as client:
        assert not client.read_mode().mode_flags & (1 << 14)


@requires_emulator
@emulator_transports
@pytest.mark.parametrize("batch", [False, True])
def test_shelf_life_and_descriptions_on_emulator(
    transport: ScaleTransport, batch: bool
) -> None:
    scale = Scale(
        "Эмулятор",
        "127.0.0.1",
        int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]),
        int(os.environ.get("SHTRIH_TEST_LOCAL_PORT", "0")),
        "unused",
        "retail",
        transport,
        upload_descriptions=True,
    )
    plu = 666 + 2 * (transport is ScaleTransport.DRIVER) + batch
    upload = upload_scale_batch if batch else upload_scale
    product = Product(plu, 1000 + plu, "Тестовый товар", 10000)
    assert upload(scale, "30", [product]) == UploadResult(1, 1)
    with open_scale(scale, "30") as client:
        has_message_slot = client.read_message_capacity() >= plu
        existing = replace(
            client.read_extended_plu(plu), group_code_or_date=42, tare_grams=150
        )
        client.write_extended_plu(existing)

    detailed = replace(
        product,
        price_kopecks=0,
        shelf_life_days=60,
        description="Состав\nУсловия хранения",
    )
    (plan,) = plan_scale(scale, "30", [detailed])
    if not has_message_slot:
        assert plan.status == "conflict" and "раскладке" in plan.reason
        shelf_only = replace(scale, upload_descriptions=False)
        assert upload(shelf_only, "30", [detailed]) == UploadResult(1, 1)
        with open_scale(scale, "30") as client:
            assert client.read_extended_plu(plu) == replace(
                existing, price_minor=0, shelf_life_days=60
            )
        return
    assert plan.status == "changed"
    assert plan.previous_price == product.price_kopecks
    assert "срок годности" in plan.reason and "описание" in plan.reason
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(plu) == existing
        assert client.read_message_line(plu, 1).text == ""

    assert upload(scale, "30", [detailed]) == UploadResult(
        1, 1, verified_lines=2, total_lines=2
    )
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(plu) == replace(
            existing, price_minor=0, shelf_life_days=60, message_number=plu
        )
        assert client.read_message_line(plu, 2).text == "Условия хранения"
    assert upload(scale, "30", [detailed]) == UploadResult(1, 0)

    shelf_disabled = replace(scale, upload_shelf_life=False)
    changed_life = replace(detailed, shelf_life_days=90)
    (plan,) = plan_scale(shelf_disabled, "30", [changed_life])
    assert plan.status == "unchanged" and "оставить 60 дн." in plan.reason
    assert upload(shelf_disabled, "30", [changed_life]) == UploadResult(1, 0)

    shorter = replace(detailed, description="Состав")
    (plan,) = plan_scale(scale, "30", [shorter])
    assert plan.status == "changed" and plan.reason == "описание: обновить"
    assert upload(scale, "30", [shorter]) == UploadResult(
        1, 1, verified_lines=1, total_lines=1
    )
    with open_scale(scale, "30") as client:
        assert client.read_message_line(plu, 1).text == "Состав"
        assert client.read_message_line(plu, 2).text == ""

    cleared = replace(product, shelf_life_days=0, description="")
    (plan,) = plan_scale(
        scale, "30", [replace(detailed, shelf_life_days=None, description=None)]
    )
    assert "срок годности: оставить 60 дн." in plan.reason
    assert "описание: оставить прежнее" in plan.reason
    (plan,) = plan_scale(scale, "30", [cleared])
    assert "описание: очистить" in plan.reason
    assert upload(scale, "30", [cleared]) == UploadResult(
        1, 1, verified_lines=1, total_lines=1
    )
    assert upload(scale, "30", [cleared]) == UploadResult(1, 0)
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(plu) == existing
        assert client.read_message_line(plu, 1).text == ""

    without_plu_readback = replace(scale, verify_plu=False)
    assert upload(without_plu_readback, "30", [detailed]) == UploadResult(
        0, 1, accepted=1, verified_lines=2, total_lines=2
    )
    without_message_readback = replace(scale, verify_messages=False)
    assert upload(without_message_readback, "30", [cleared]) == UploadResult(
        0, 1, accepted=1, accepted_lines=2, total_lines=2
    )
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(plu) == existing
        assert client.read_message_line(plu, 1).text == ""


@requires_emulator
@pytest.mark.udp
@pytest.mark.parametrize("batch", [False, True])
def test_stop_after_current_scale_on_udp_emulator(tmp_path: Path, batch: bool) -> None:
    current = Scale(
        "Текущие",
        "127.0.0.1",
        int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]),
        0,
        "current",
        "current",
        batch_upload=batch,
        fast_load=True,
    )
    pending = replace(
        current, name="Следующие", password_env="pending", profile="pending"
    )
    source = Source("http://127.0.0.1", "base", "USER", "PASSWORD")
    settings = Settings(
        {"default": source}, {}, {"current": current, "pending": pending}
    )
    first = 300 if batch else 310
    written = [
        Product(plu, 20000 + plu, f"Товар {plu}", 12345)
        for plu in range(first, first + 2)
    ]
    untouched = Product(first + 2, 20000 + first + 2, "Следующий товар", 12345)
    stopping = False
    outcomes: list[Outcome] = []

    def request_stop(progress: ScaleProgress) -> None:
        nonlocal stopping
        assert progress.key == "current"
        if progress.message.startswith("Запись и проверка: подтверждено"):
            stopping = True

    def password(key: str) -> str:
        assert key == "current"
        return "30"

    run_scales(
        settings,
        ["current", "pending"],
        "sync",
        password,
        lambda _message: None,
        outcomes.append,
        prepared={
            "current": CatalogResult(written, []),
            "pending": CatalogResult([untouched], []),
        },
        diagnostics_directory=tmp_path,
        on_scale_progress=request_stop,
        stop_requested=lambda: stopping,
    )

    assert stopping
    assert [(result.key, result.ok, result.unprocessed) for result in outcomes] == [
        ("current", True, False),
        ("pending", False, True),
    ]
    with open_scale(current, "30") as client:
        assert not client.read_mode().mode_flags & (1 << 14)
    plan = plan_scale(current, "30", [*written, untouched])
    assert [entry.status for entry in plan] == ["unchanged", "unchanged", "new"]


@requires_emulator
@pytest.mark.udp
def test_debug_report_keeps_all_plu_reads_on_emulator(tmp_path: Path) -> None:
    data = tmp_path / "data"
    save_log_settings(data, LogSettings(level="DEBUG", max_mib=50))
    scale = Scale(
        "Эмулятор",
        "127.0.0.1",
        int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]),
        int(os.environ.get("SHTRIH_TEST_LOCAL_PORT", "0")),
        "unused",
        "retail",
        ScaleTransport.UDP,
    )
    products = [
        Product(plu, 50000 + offset, f"Товар {plu}", 10000 + offset)
        for offset, plu in enumerate(range(400, 605))
    ]

    with Trace("Выгрузка", data, transport="udp") as trace:
        result = upload_scale_batch(scale, "30", products, trace=trace)

    assert result.confirmed == len(products)
    assert trace.reference
    report = resolve_report(data, trace.reference)
    assert "Операция " in report
    assert f"ПЛУ {products[0].plu} · Чтение расширенного ПЛУ" in report
    assert f"ПЛУ {products[-1].plu} · Чтение расширенного ПЛУ" in report
    assert report.count("Чтение расширенного ПЛУ") == len(products)
    assert len(report.splitlines()) > 160
    assert "Ранних событий вне отчёта" not in report
