import os
from dataclasses import replace
from pathlib import Path

import pytest

from shtrih_print_sync.catalog import Product
from shtrih_print_sync.config import Scale, ScaleTransport
from shtrih_print_sync.diagnostic_settings import LogSettings, save_log_settings
from shtrih_print_sync.diagnostics import Trace, resolve_report
from shtrih_print_sync.scale import (
    ScaleError,
    UploadResult,
    check_scale,
    open_scale,
    plan_scale,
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
        ScaleTransport.UDP,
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
