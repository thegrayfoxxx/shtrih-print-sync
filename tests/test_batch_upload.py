from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    ExtendedPlu,
)

from shtrih_print_sync.catalog import Product
from shtrih_print_sync.config import Scale
from shtrih_print_sync.diagnostics import Trace
from shtrih_print_sync.scale import ScaleError, upload_scale_batch

DEVICE = Scale("Весы", "127.0.0.1", 1111, 0, "unused", "retail")


def _make_client(plu_to_item_code):
    """plu_to_item_code: dict mapping PLU number -> item code on the scale."""

    def upload_catalog(records):
        expected_numbers = sorted(plu_to_item_code.keys())
        actual_numbers = sorted(record.number for record in records)
        assert actual_numbers == expected_numbers, (
            actual_numbers,
            expected_numbers,
        )
        results = []
        for record in records:
            item_code = plu_to_item_code[record.number]
            results.append(
                CatalogEntryResult(
                    record.number,
                    CatalogEntryStatus.VERIFIED
                    if item_code == record.item_code
                    else CatalogEntryStatus.REJECTED,
                )
            )
        return SimpleNamespace(entries=tuple(results))

    return SimpleNamespace(
        read_plu_capacity=lambda: 100,
        read_status=lambda: SimpleNamespace(decimal_places=2),
        read_extended_plu=lambda plu: ExtendedPlu(
            number=plu,
            item_code=plu_to_item_code[plu],
            name="Товар",
            price_minor=1000,
        ),
        find_plu_by_item_code=lambda code: next(
            plu for plu, ic in plu_to_item_code.items() if ic == code
        ),
        upload_catalog=upload_catalog,
    )


@contextmanager
def _fake_open_scale(plu_to_item_code):
    client = _make_client(plu_to_item_code)
    try:
        yield client
    finally:
        pass


def test_batch_upload_all_verified(monkeypatch):
    products = [
        Product(1, 100, "Товар 1", 10000),
        Product(2, 200, "Товар 2", 20000),
        Product(3, 300, "Товар 3", 30000),
    ]
    plu_to_item_code = {1: 100, 2: 200, 3: 300}

    monkeypatch.setattr(
        "shtrih_print_sync.scale.open_scale",
        lambda *args, **kwargs: _fake_open_scale(plu_to_item_code),
    )
    with Trace("Тест", Path("/tmp")) as trace:
        result = upload_scale_batch(DEVICE, "1234", products, trace=trace)
    assert result.confirmed == 3
    assert result.written == 3


def test_batch_upload_some_failed(monkeypatch):
    products = [
        Product(1, 100, "Товар 1", 10000),
        Product(2, 200, "Товар 2", 20000),
    ]
    plu_to_item_code = {1: 100, 2: 200}

    def upload_catalog(records):
        results = []
        for record in records:
            status = (
                CatalogEntryStatus.VERIFIED
                if record.number == 1
                else CatalogEntryStatus.REJECTED
            )
            results.append(CatalogEntryResult(record.number, status))
        return SimpleNamespace(entries=tuple(results))

    client = SimpleNamespace(
        read_plu_capacity=lambda: 100,
        read_status=lambda: SimpleNamespace(decimal_places=2),
        read_extended_plu=lambda plu: ExtendedPlu(
            number=plu,
            item_code=plu_to_item_code[plu],
            name="Товар",
            price_minor=1000,
        ),
        find_plu_by_item_code=lambda code: next(
            plu for plu, ic in plu_to_item_code.items() if ic == code
        ),
        upload_catalog=upload_catalog,
    )

    monkeypatch.setattr(
        "shtrih_print_sync.scale.open_scale",
        lambda *args, **kwargs: nullcontext(client),
    )
    with pytest.raises(ScaleError, match="весы отклонили запись"):
        with Trace("Тест", Path("/tmp")) as trace:
            upload_scale_batch(DEVICE, "1234", products, trace=trace)


def test_batch_upload_acknowledged_not_written(monkeypatch):
    products = [Product(1, 100, "Товар 1", 10000)]

    def upload_catalog(records):
        return SimpleNamespace(
            entries=(CatalogEntryResult(1, CatalogEntryStatus.ACKNOWLEDGED),)
        )

    client = SimpleNamespace(
        read_plu_capacity=lambda: 100,
        read_status=lambda: SimpleNamespace(decimal_places=2),
        read_extended_plu=lambda plu: ExtendedPlu(
            number=plu, item_code=100, name="Товар", price_minor=1000
        ),
        find_plu_by_item_code=lambda code: 1,
        upload_catalog=upload_catalog,
    )

    monkeypatch.setattr(
        "shtrih_print_sync.scale.open_scale",
        lambda *args, **kwargs: nullcontext(client),
    )
    with Trace("Тест", Path("/tmp")) as trace:
        result = upload_scale_batch(DEVICE, "1234", products, trace=trace)
    assert result.confirmed == 1
    assert result.written == 0


def test_batch_upload_empty_products_raises(monkeypatch):
    with pytest.raises(ValueError, match="Выборка весовых товаров пуста"):
        with Trace("Тест", Path("/tmp")) as trace:
            upload_scale_batch(DEVICE, "1234", [], trace=trace)
