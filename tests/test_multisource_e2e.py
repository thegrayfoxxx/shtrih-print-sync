import asyncio
import base64
import json
import os
import socket
import time
import tomllib
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from shtrih_print_sdk import DeviceError, ExtendedPlu

from shtrih_print_sync.application.results import Outcome, PreparationError
from shtrih_print_sync.domain.catalog import Product
from shtrih_print_sync.domain.schedule import Schedule
from shtrih_print_sync.domain.settings import MissingSku, MultipleSku, Prices
from shtrih_print_sync.domain.values import EMPTY_GUID
from shtrih_print_sync.infrastructure import jobs
from shtrih_print_sync.infrastructure.automation import Scheduler
from shtrih_print_sync.infrastructure.odata import client as odata_client
from shtrih_print_sync.infrastructure.odata.prices import UNF_PRICES, UNIT_CATALOG
from shtrih_print_sync.infrastructure.odata.unf import (
    SCALE_RULE_TYPE,
    UNF_PLU,
    UNF_RULES,
    UNF_SKU,
)
from shtrih_print_sync.infrastructure.scales.client import check_scale, open_scale
from shtrih_print_sync.infrastructure.storage.automation import fingerprint
from shtrih_print_sync.infrastructure.storage.config import load_settings
from shtrih_print_sync.infrastructure.storage.local import LocalSettings

requires_emulator = pytest.mark.skipif(
    "SHTRIH_TEST_EMULATOR_PORT" not in os.environ,
    reason="Requires a fresh loopback emulator",
)

METADATA = """\
<Schema>
  <EntityType Name="Goods">
    <Key><PropertyRef Name="Ref_Key"/></Key>
    <Property Name="Ref_Key" Type="Edm.Guid"/>
    <Property Name="PLU" Type="Edm.Int32"/>
    <Property Name="Code" Type="Edm.Int32"/>
    <Property Name="Description" Type="Edm.String"/>
    <Property Name="Price" Type="Edm.Decimal"/>
  </EntityType>
  <EntitySet Name="Catalog_Goods" EntityType="Goods"/>
</Schema>
"""

SHOP_PRODUCT = {
    "Ref_Key": "00000000-0000-0000-0000-000000000071",
    "PLU": 71,
    "Code": 7101,
    "Description": "Яблоки",
    "Price": "129.90",
}
WAREHOUSE_PRODUCT = {
    "Ref_Key": "00000000-0000-0000-0000-000000000072",
    "PLU": 72,
    "Code": 7202,
    "Description": "Груши",
    "Price": "249.50",
}
GOOD_PLU = SHOP_PRODUCT["PLU"]
GOOD_CODE = SHOP_PRODUCT["Code"]
GOOD_PRICE = 12990
FAILED_PLU = WAREHOUSE_PRODUCT["PLU"]
FAILED_CODE = WAREHOUSE_PRODUCT["Code"]
FAILED_PRICE = 24950
FAILED_SENTINEL_CODE = 999072
FAILED_SENTINEL_PRICE = 11111

UNF_METADATA = f"""\
  <EntityType Name="Prices">
    <Key><PropertyRef Name="Seq"/></Key>
    <Property Name="Seq" Type="Edm.Int32"/>
    <Property Name="Product" Type="Edm.Guid"/>
    <Property Name="Kind" Type="Edm.Guid"/>
    <Property Name="Price" Type="Edm.Decimal"/>
    <Property Name="Характеристика_Key" Type="Edm.Guid"/>
    <Property Name="ЕдиницаИзмерения" Type="Edm.String"/>
    <Property Name="ЕдиницаИзмерения_Type" Type="Edm.String"/>
  </EntityType>
  <EntityType Name="Unit">
    <Key><PropertyRef Name="Ref_Key"/></Key>
    <Property Name="Ref_Key" Type="Edm.Guid"/>
    <Property Name="Code" Type="Edm.String"/>
  </EntityType>
  <EntitySet Name="{UNF_PRICES}" EntityType="Prices"/>
  <EntitySet Name="{UNIT_CATALOG}" EntityType="Unit"/>
"""
KILO = "00000000-0000-0000-0000-000000000166"
PIECE = "00000000-0000-0000-0000-000000000796"
KIND_FILTER = "Kind eq guid'00000000-0000-0000-0000-000000000001'"


@dataclass
class ODataFixture:
    username: str
    password: str
    products: list[dict[str, object]]
    url: str = ""
    fail: bool = False
    credentials: set[tuple[str, str]] = field(default_factory=set)
    paths: list[str] = field(default_factory=list)


def basic_credentials(header: str | None) -> tuple[str, str]:
    if not header:
        return "", ""
    scheme, _, payload = header.partition(" ")
    if scheme.lower() != "basic":
        return scheme, payload
    try:
        decoded = base64.b64decode(payload, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return "<invalid>", header
    username, separator, password = decoded.partition(":")
    return (username, password) if separator else ("<invalid>", header)


@contextmanager
def odata_source(
    products: list[dict[str, object]],
    *,
    username: str,
    password: str,
    sku_rows: list[dict[str, object]] | None = None,
    price_rows: list[dict[str, object]] | None = None,
    changed_products: list[dict[str, object]] | None = None,
    delay_ms: int = 0,
) -> Generator[ODataFixture]:
    state = ODataFixture(username, password, products)

    class SourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            state.paths.append(url.path)
            if delay_ms:
                time.sleep(delay_ms / 1000)
            state.credentials.add(basic_credentials(self.headers.get("Authorization")))
            if state.fail:
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if url.path.endswith("/$metadata"):
                body = METADATA
                if price_rows is not None:
                    body = body.replace("</Schema>", UNF_METADATA + "</Schema>")
                if sku_rows is not None:
                    body = body.replace(
                        "</Schema>",
                        f"""
  <EntityType Name="Sku">
    <Key><PropertyRef Name="SKU"/></Key>
    <Property Name="SKU" Type="Edm.Int32"/>
    <Property Name="Номенклатура_Key" Type="Edm.Guid"/>
    <Property Name="Характеристика_Key" Type="Edm.Guid"/>
    <Property Name="Партия_Key" Type="Edm.Guid"/>
  </EntityType>
  <EntitySet Name="{UNF_SKU}" EntityType="Sku"/>
</Schema>""",
                    )
            else:
                path = unquote(url.path).split("/")
                is_count = path[-1] == "$count"
                entity = path[-2] if is_count else path[-1]
                rows = (sku_rows or []) if entity == UNF_SKU else state.products
                query = parse_qs(url.query)
                if entity in (UNF_PRICES, UNIT_CATALOG):
                    if entity == UNF_PRICES:
                        keys = " or ".join(
                            f"Product eq guid'{row['Ref_Key']}'" for row in products
                        )
                        expected = f"({KIND_FILTER}) and ({keys})"
                        rows = price_rows or []
                        # При блокировке первого товара остаётся только второй.
                        second = products[1]["Ref_Key"]
                        single = f"({KIND_FILTER}) and (Product eq guid'{second}')"
                        if query.get("$filter") == [single]:
                            expected = single
                            rows = [row for row in rows if row["Product"] == second]
                    else:
                        expected = "Code eq '166'"
                        rows = [{"Ref_Key": KILO, "Code": "166"}]
                    if query.get("$filter") != [expected]:
                        self.send_error(400)
                        return
                    if not is_count:
                        selected = query["$select"][0].split(",")
                        rows = [{key: row[key] for key in selected} for row in rows]
                skip = int(query.get("$skip", ["0"])[0])
                if is_count:
                    body = str(len(rows))
                else:
                    top = int(query["$top"][0])
                    body = json.dumps({"value": rows[skip : skip + top]})
                    if entity == "Catalog_Goods" and changed_products is not None:
                        state.products = changed_products
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler) as server:
        server.daemon_threads = True
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        state.url = f"http://127.0.0.1:{server.server_port}/base"
        try:
            yield state
        finally:
            server.shutdown()
            worker.join(timeout=5)


@contextmanager
def unf_shop(tmp_path: Path, port: int, unit: str, *, skip: bool):
    products: list[dict[str, object]] = [
        {**SHOP_PRODUCT, "PLU": 76, "Code": 7601},
        {**WAREHOUSE_PRODUCT, "PLU": 77, "Code": 7702},
    ]
    prices: list[dict[str, object]] = [
        {
            "Seq": index,
            "Product": product["Ref_Key"],
            "Price": "49.00" if index == 1 else product["Price"],
            "Характеристика_Key": EMPTY_GUID,
            "ЕдиницаИзмерения": unit if index == 1 else KILO,
            "ЕдиницаИзмерения_Type": f"StandardODATA.{UNIT_CATALOG}",
        }
        for index, product in enumerate(products, start=1)
    ]
    with odata_source(
        products, username="shop-user", password="shop-password", price_rows=prices
    ) as shop:
        path = tmp_path / "config.toml"
        write_multisource_config(path, shop=shop, warehouse=shop, emulator_port=port)
        settings = load_settings(path)
        settings.profiles["shop_fruits"] = replace(
            settings.profiles["shop_fruits"],
            price=None,
            product_key="Ref_Key",
            prices=Prices(
                UNF_PRICES, "Product", "Price", KIND_FILTER, skip_wrong_unit=skip
            ),
        )
        yield settings


UNF_SECRETS = {
    "SHOP_ODATA_USER": "shop-user",
    "SHOP_ODATA_PASSWORD": "shop-password",
    "COUNTER_PASSWORD": "30",
}


@pytest.mark.parametrize("mode", ["stop", "skip", "kg"])
def test_unf_prices_without_period(tmp_path: Path, monkeypatch, mode: str) -> None:
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as trap:
        trap.bind(("127.0.0.1", 0))
        unit = KILO if mode == "kg" else PIECE
        with unf_shop(
            tmp_path, trap.getsockname()[1], unit, skip=mode == "skip"
        ) as settings:
            if mode == "stop":
                outcomes = []
                jobs.run_scales(
                    settings,
                    ["counter"],
                    "sync",
                    UNF_SECRETS.__getitem__,
                    lambda _: None,
                    outcomes.append,
                    diagnostics_directory=tmp_path,
                )
                (result,) = outcomes
                assert not result.ok and "не за килограмм" in result.message
                trap.setblocking(False)
                with pytest.raises(BlockingIOError):
                    trap.recvfrom(4096)
                return
            catalog = asyncio.run(
                jobs.prepare_upload(settings, ["counter"], UNF_SECRETS.__getitem__)
            )["shop_fruits"]
            assert not isinstance(catalog, PreparationError), catalog
            expected = [Product(77, 7702, "Груши", 24950)]
            if mode == "kg":
                expected.insert(0, Product(76, 7601, "Яблоки", 4900))
                assert not catalog.skipped
            else:
                assert len(catalog.skipped) == 1
                assert "не за килограмм" in catalog.skipped[0]
            assert catalog.products == expected


@requires_emulator
@pytest.mark.udp
def test_unf_skip_preserves_existing_plu(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())
    port = int(os.environ["SHTRIH_TEST_EMULATOR_PORT"])
    with unf_shop(tmp_path, port, PIECE, skip=True) as settings:
        counter = settings.scales["counter"]
        sentinel = ExtendedPlu(
            number=76, item_code=7601, name="Старые яблоки", price_minor=11111
        )
        with open_scale(counter, "30") as client:
            client.write_extended_plu(sentinel)
        outcomes = []
        jobs.run_scales(
            settings,
            ["counter"],
            "sync",
            UNF_SECRETS.__getitem__,
            lambda _: None,
            outcomes.append,
            diagnostics_directory=tmp_path,
        )
        (result,) = outcomes
        assert result.ok and result.partial and "не за килограмм" in result.message
        with open_scale(counter, "30") as client:
            assert client.read_extended_plu(76).price_minor == sentinel.price_minor
            assert client.read_extended_plu(77).price_minor == 24950


@requires_emulator
@pytest.mark.udp
def test_exchange_rule_strict_then_assigned(tmp_path: Path, monkeypatch) -> None:
    port = int(os.environ["SHTRIH_TEST_EMULATOR_PORT"])
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())
    with unf_shop(tmp_path, port, KILO, skip=False) as settings:
        counter = settings.scales["counter"]
        base = replace(
            settings.profiles[counter.profile],
            plu=None,
            code=None,
            exchange_rule="00000000-0000-0000-0000-000000000033",
        )
        read_rows = odata_client.read_rows

        async def registers(db, entity, fields, condition, **kwargs):
            if entity == UNF_RULES:
                return [{"ТипПодключаемогоОборудования": SCALE_RULE_TYPE}]
            if entity == UNF_SKU:
                return [
                    {
                        "Номенклатура_Key": item["Ref_Key"],
                        "SKU": number,
                        "Характеристика_Key": EMPTY_GUID,
                        "Партия_Key": EMPTY_GUID,
                    }
                    for item, number in [
                        (SHOP_PRODUCT, 7801),
                        (SHOP_PRODUCT, 7802),
                        (WAREHOUSE_PRODUCT, 7901),
                    ]
                ]
            if entity == UNF_PLU:
                return [
                    {"КодТовараSKU": 7802, "КодТовараPLU": 78},
                    {"КодТовараSKU": 7901, "КодТовараPLU": 79},
                ]
            return await read_rows(db, entity, fields, condition, **kwargs)

        monkeypatch.setattr(odata_client, "read_rows", registers)
        with open_scale(counter, "30") as client:
            client.write_extended_plu(
                ExtendedPlu(number=78, item_code=7802, name="Яблоки", price_minor=11111)
            )
        for policy in (MultipleSku.STOP, MultipleSku.ASSIGNED):
            settings.profiles[counter.profile] = replace(base, multiple_sku=policy)
            outcomes = []
            jobs.run_scales(
                settings,
                ["counter"],
                "sync",
                UNF_SECRETS.__getitem__,
                lambda _: None,
                outcomes.append,
                diagnostics_directory=tmp_path,
            )
            (outcome,) = outcomes
            with open_scale(counter, "30") as client:
                record = client.read_extended_plu(78)
                if policy is MultipleSku.STOP:
                    assert not outcome.ok and "несколько SKU" in outcome.message
                    assert record.price_minor == 11111
                else:
                    assert outcome.ok and not outcome.partial, outcome.message
                    assert "SKU 7802" in outcome.message and "ПЛУ 78" in outcome.message
                    assert record.price_minor == 4900 and record.item_code == 7802
                    assert client.read_extended_plu(79).price_minor == 24950


def write_multisource_config(
    path: Path,
    *,
    shop: ODataFixture,
    warehouse: ODataFixture,
    emulator_port: int,
) -> None:
    failed_scale_port = (
        emulator_port + 1 if emulator_port < 65535 else emulator_port - 1
    )
    path.write_text(
        f"""\
[sources.shop]
url = "{shop.url}"
username_env = "SHOP_ODATA_USER"
password_env = "SHOP_ODATA_PASSWORD"

[sources.warehouse]
url = "{warehouse.url}"
username_env = "WAREHOUSE_ODATA_USER"
password_env = "WAREHOUSE_ODATA_PASSWORD"

[mappings.shop_goods]
source = "shop"
entity = "Catalog_Goods"
plu = "PLU"
code = "Code"
name = "Description"
price = "Price"

[mappings.warehouse_goods]
source = "warehouse"
entity = "Catalog_Goods"
plu = "PLU"
code = "Code"
name = "Description"
price = "Price"

[profiles.shop_fruits]
source = "shop"
mapping = "shop_goods"
filter = "DeletionMark eq false"

[profiles.warehouse_vegetables]
source = "warehouse"
mapping = "warehouse_goods"
filter = "DeletionMark eq false"

[scales.counter]
name = "Прилавок"
host = "127.0.0.1"
port = {emulator_port}
password_env = "COUNTER_PASSWORD"
profile = "shop_fruits"

[scales.backroom]
name = "Склад"
host = "127.0.0.1"
port = {failed_scale_port}
password_env = "BACKROOM_PASSWORD"
profile = "warehouse_vegetables"
""",
        encoding="utf-8",
    )


@requires_emulator
@pytest.mark.udp
def test_background_change_from_odata_to_scale(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    port = int(os.environ["SHTRIH_TEST_EMULATOR_PORT"])
    row: dict[str, object] = {
        **SHOP_PRODUCT,
        "PLU": 21003,
        "Code": 21103,
        "Price": "12.50",
    }
    with odata_source([row], username="shop-user", password="shop-password") as shop:
        path = tmp_path / "test.toml"
        write_multisource_config(path, shop=shop, warehouse=shop, emulator_port=port)
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        storage = LocalSettings(tmp_path)
        monkeypatch.setattr(storage, "read", lambda: raw)
        monkeypatch.setattr(storage, "get_secret", UNF_SECRETS.__getitem__)
        now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        worker = Scheduler(storage, lambda: now)
        worker.store.request(
            "shop",
            Schedule("Магазин", "changes", scales=("counter",)),
            fingerprint(raw),
        )
        worker.tick()
        rule = worker.store.read().rules["shop"]
        assert rule.phase == "ready", rule.report
        scale = load_settings(path).scales["counter"]
        with open_scale(scale, "30") as client, pytest.raises(DeviceError):
            client.read_extended_plu(21003)
        worker.store.activate("shop", rule.revision, fingerprint(raw), at=now)
        for price in (1250, 1300):
            now += timedelta(minutes=5)
            row["Price"] = f"{price / 100:.2f}"
            worker.tick()
            with open_scale(scale, "30") as client:
                assert client.read_extended_plu(21003).price_minor == price


def test_changed_page_blocks_only_affected_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(odata_client, "PAGE_SIZE", 1)
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as trap,
        odata_source(
            [dict(SHOP_PRODUCT), dict(WAREHOUSE_PRODUCT)],
            changed_products=[
                dict(SHOP_PRODUCT, Price="50.00"),
                dict(WAREHOUSE_PRODUCT),
            ],
            username="shop-user",
            password="shop-password",
        ) as shop,
        odata_source(
            [dict(WAREHOUSE_PRODUCT)],
            username="warehouse-user",
            password="warehouse-password",
        ) as warehouse,
    ):
        trap.bind(("127.0.0.1", 0))
        path = tmp_path / "config.toml"
        write_multisource_config(
            path, shop=shop, warehouse=warehouse, emulator_port=trap.getsockname()[1]
        )
        settings = load_settings(path)
        secrets = {
            **UNF_SECRETS,
            "WAREHOUSE_ODATA_USER": "warehouse-user",
            "WAREHOUSE_ODATA_PASSWORD": "warehouse-password",
        }
        prepared = asyncio.run(
            jobs.prepare_upload(settings, ["counter", "backroom"], secrets.__getitem__)
        )
        other = prepared["warehouse_vegetables"]
        assert (
            not isinstance(other, PreparationError)
            and other.products[0].price_kopecks == FAILED_PRICE
        )
        outcomes = []
        jobs.run_scales(
            settings,
            ["counter"],
            "sync",
            secrets.__getitem__,
            lambda _: None,
            outcomes.append,
            prepared=prepared,
            diagnostics_directory=tmp_path,
        )
        (outcome,) = outcomes
        assert not outcome.ok and "изменились во время чтения" in outcome.message
        trap.setblocking(False)
        with pytest.raises(BlockingIOError):
            trap.recvfrom(4096)


@requires_emulator
@pytest.mark.udp
def test_sources_isolate_profiles_and_continue_after_one_source_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emulator_port = int(os.environ["SHTRIH_TEST_EMULATOR_PORT"])
    secrets = {
        "SHOP_ODATA_USER": "shop-user",
        "SHOP_ODATA_PASSWORD": "shop-password",
        "WAREHOUSE_ODATA_USER": "warehouse-user",
        "WAREHOUSE_ODATA_PASSWORD": "warehouse-password",
        "COUNTER_PASSWORD": "30",
        "BACKROOM_PASSWORD": "30",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    requested: list[str] = []

    def get_secret(name: str) -> str:
        requested.append(name)
        return secrets[name]

    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    with (
        odata_source(
            [dict(SHOP_PRODUCT)],
            username="shop-user",
            password="shop-password",
        ) as shop,
        odata_source(
            [dict(WAREHOUSE_PRODUCT)],
            username="warehouse-user",
            password="warehouse-password",
        ) as warehouse,
    ):
        config_path = tmp_path / "config.toml"
        write_multisource_config(
            config_path,
            shop=shop,
            warehouse=warehouse,
            emulator_port=emulator_port,
        )
        settings = load_settings(config_path)

        assert set(settings.sources) == {"shop", "warehouse"}
        assert settings.sources["shop"].username_env == "SHOP_ODATA_USER"
        assert settings.sources["shop"].password_env == "SHOP_ODATA_PASSWORD"
        assert settings.sources["warehouse"].username_env == "WAREHOUSE_ODATA_USER"
        assert settings.sources["warehouse"].password_env == "WAREHOUSE_ODATA_PASSWORD"
        assert settings.profiles["shop_fruits"].source_id == "shop"
        assert settings.profiles["shop_fruits"].mapping_id == "shop_goods"
        assert settings.profiles["warehouse_vegetables"].source_id == "warehouse"
        assert settings.profiles["warehouse_vegetables"].mapping_id == "warehouse_goods"
        assert settings.scales["counter"].profile == "shop_fruits"
        assert settings.scales["backroom"].profile == "warehouse_vegetables"

        catalogs = asyncio.run(
            jobs.prepare_upload(settings, ["counter", "backroom"], get_secret)
        )

        assert set(catalogs) == {"shop_fruits", "warehouse_vegetables"}
        shop_catalog = catalogs["shop_fruits"]
        warehouse_catalog = catalogs["warehouse_vegetables"]
        assert not isinstance(shop_catalog, PreparationError), shop_catalog
        assert not isinstance(warehouse_catalog, PreparationError), warehouse_catalog
        assert shop_catalog.products == [
            Product(GOOD_PLU, GOOD_CODE, "Яблоки", GOOD_PRICE)
        ]
        assert warehouse_catalog.products == [
            Product(FAILED_PLU, FAILED_CODE, "Груши", FAILED_PRICE)
        ]
        assert (
            shop_catalog.products[0].price_kopecks
            != warehouse_catalog.products[0].price_kopecks
        )

        assert {"SHOP_ODATA_USER", "SHOP_ODATA_PASSWORD"} <= set(requested)
        assert {
            "WAREHOUSE_ODATA_USER",
            "WAREHOUSE_ODATA_PASSWORD",
        } <= set(requested)
        assert shop.credentials == {("shop-user", "shop-password")}
        assert warehouse.credentials == {("warehouse-user", "warehouse-password")}
        assert any(path.endswith("/$metadata") for path in shop.paths)
        assert any(path.endswith("/$metadata") for path in warehouse.paths)

        counter = settings.scales["counter"]
        assert check_scale(counter, "30") > max(GOOD_PLU, FAILED_PLU)
        good_sentinel = ExtendedPlu(
            number=GOOD_PLU,
            item_code=GOOD_CODE,
            name="Старое яблоко",
            price_minor=100,
        )
        bad_sentinel = ExtendedPlu(
            number=FAILED_PLU,
            item_code=FAILED_SENTINEL_CODE,
            name="Старый товар",
            price_minor=FAILED_SENTINEL_PRICE,
        )
        with open_scale(counter, "30") as client:
            client.write_extended_plu(good_sentinel)
            client.write_extended_plu(bad_sentinel)

        warehouse.fail = True
        outcomes: list[Outcome] = []
        jobs.run_scales(
            settings,
            ["counter", "backroom"],
            "sync",
            get_secret,
            lambda _message: None,
            outcomes.append,
            diagnostics_directory=tmp_path,
        )

        assert [outcome.key for outcome in outcomes] == ["counter", "backroom"]
        assert outcomes[0].ok, outcomes[0].message
        assert "Подтверждено 1" in outcomes[0].message
        assert not outcomes[1].ok
        assert "HTTP 500" in outcomes[1].message

        with open_scale(counter, "30") as client:
            good = client.read_extended_plu(GOOD_PLU)
            bad = client.read_extended_plu(FAILED_PLU)
            assert client.find_plu_by_item_code(GOOD_CODE) == GOOD_PLU
            with pytest.raises(DeviceError) as not_written:
                client.find_plu_by_item_code(FAILED_CODE)
            assert not_written.value.code in (139, 156)

        assert (good.item_code, good.name, good.price_minor) == (
            GOOD_CODE,
            "Яблоки",
            GOOD_PRICE,
        )
        assert (bad.item_code, bad.name, bad.price_minor) == (
            FAILED_SENTINEL_CODE,
            "Старый товар",
            FAILED_SENTINEL_PRICE,
        )
        assert shop.credentials == {("shop-user", "shop-password")}
        assert warehouse.credentials == {("warehouse-user", "warehouse-password")}


@requires_emulator
@pytest.mark.udp
@pytest.mark.parametrize("missing_sku", [False, True], ids=["excluded", "missing-sku"])
def test_omitted_product_does_not_change_existing_plu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_sku: bool
) -> None:
    emulator_port = int(os.environ["SHTRIH_TEST_EMULATOR_PORT"])
    included_plu = 75 if missing_sku else 73
    excluded_plu = 74
    excluded_code = 7401
    included: dict[str, object] = {**SHOP_PRODUCT, "PLU": included_plu, "Code": 7301}
    excluded: dict[str, object] = {
        **WAREHOUSE_PRODUCT,
        "PLU": excluded_plu,
        "Code": excluded_code,
    }
    secrets = {
        "SHOP_ODATA_USER": "shop-user",
        "SHOP_ODATA_PASSWORD": "shop-password",
        "COUNTER_PASSWORD": "30",
    }
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    sku_rows = (
        [
            {
                "SKU": included_plu,
                "Номенклатура_Key": included["Ref_Key"],
                "Характеристика_Key": EMPTY_GUID,
                "Партия_Key": EMPTY_GUID,
            }
        ]
        if missing_sku
        else None
    )
    with odata_source(
        [included, excluded],
        username="shop-user",
        password="shop-password",
        sku_rows=sku_rows,
    ) as shop:
        config_path = tmp_path / "config.toml"
        write_multisource_config(
            config_path, shop=shop, warehouse=shop, emulator_port=emulator_port
        )
        settings = load_settings(config_path)
        base = settings.profiles["shop_fruits"]
        if missing_sku:
            profile = replace(
                base, sku_as_plu=True, plu=None, code=None, product_key="Ref_Key"
            )
            settings.profiles["shop_fruits"] = profile
            blocked = asyncio.run(
                jobs.prepare_upload(settings, ["counter"], secrets.__getitem__)
            )["shop_fruits"]
            assert (
                isinstance(blocked, PreparationError)
                and "Груши" in blocked.message
                and "Не найден SKU" in blocked.message
            )
            settings.profiles["shop_fruits"] = replace(
                profile, missing_sku=MissingSku.SKIP
            )
        else:
            settings.profiles["shop_fruits"] = replace(
                base, excluded_products=(str(excluded["Ref_Key"]),)
            )
        counter = settings.scales["counter"]
        sentinel = ExtendedPlu(
            number=excluded_plu,
            item_code=excluded_code,
            name="Старые груши",
            price_minor=11111,
        )
        with open_scale(counter, "30") as client:
            client.write_extended_plu(sentinel)

        prepared = asyncio.run(
            jobs.prepare_upload(settings, ["counter"], secrets.__getitem__)
        )
        catalog = prepared["shop_fruits"]
        assert not isinstance(catalog, PreparationError), catalog
        if missing_sku:
            assert not catalog.excluded
            assert len(catalog.skipped) == 1 and "Груши" in catalog.skipped[0]
        else:
            assert catalog.excluded == ("Груши",)
            assert not catalog.skipped

        outcomes: list[Outcome] = []
        jobs.run_scales(
            settings,
            ["counter"],
            "sync",
            secrets.__getitem__,
            lambda _message: None,
            outcomes.append,
            prepared=prepared,
            diagnostics_directory=tmp_path,
        )

        (outcome,) = outcomes
        assert outcome.ok and outcome.partial is missing_sku, outcome.message
        if missing_sku:
            assert "Не найден SKU" in outcome.message
        with open_scale(counter, "30") as client:
            assert client.read_extended_plu(included_plu).price_minor == GOOD_PRICE
            retained = client.read_extended_plu(excluded_plu)
            assert (retained.item_code, retained.name, retained.price_minor) == (
                sentinel.item_code,
                sentinel.name,
                sentinel.price_minor,
            )
