import os
from dataclasses import replace

import pytest

from shtrih_print_sync.catalog import Product
from shtrih_print_sync.config import Scale, ScaleTransport
from shtrih_print_sync.scale import (
    ScaleError,
    UploadResult,
    check_scale,
    open_scale,
    upload_scale,
)


@pytest.mark.skipif(
    "SHTRIH_TEST_EMULATOR_PORT" not in os.environ,
    reason="Requires a fresh loopback emulator",
)
@pytest.mark.parametrize(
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
