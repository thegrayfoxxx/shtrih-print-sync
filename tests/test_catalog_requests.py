"""Контракт чтения карточек и цен УНФ через реальную публикацию HTTP."""

import asyncio
import json
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from python_1c_odata import Infobase

from shtrih_print_sync.domain.catalog import Product
from shtrih_print_sync.domain.settings import Prices, Profile
from shtrih_print_sync.domain.values import EMPTY_GUID
from shtrih_print_sync.infrastructure.odata.prices import UNF_PRICES, UNIT_CATALOG
from shtrih_print_sync.infrastructure.odata.source import read_catalog

GOODS = "Catalog_Goods"
KG = str(UUID(int=166))
FIELDS = {
    GOODS: "Ref_Key,PLU,Code,Name,Note",
    UNF_PRICES: (
        "Seq,Item,Price,Period,Характеристика_Key,ЕдиницаИзмерения,ЕдиницаИзмерения_Type"
    ),
    UNIT_CATALOG: "Ref_Key,Code",
}


def metadata() -> str:
    schema = []
    for entity, selection in FIELDS.items():
        fields = selection.split(",")
        # Срок опубликован без единицы: пара необязательных полей не читается.
        if entity == GOODS:
            fields.append("ShelfLife")
        properties = "".join(
            f'<Property Name="{field}" Type="Edm.String"/>' for field in fields
        )
        schema.append(
            f'<EntityType Name="{entity}">'
            f'<Key><PropertyRef Name="{fields[0]}"/></Key>{properties}</EntityType>'
            f'<EntitySet Name="{entity}" EntityType="{entity}"/>'
        )
    return "<Schema>" + "".join(schema) + "</Schema>"


def test_catalog_http_batches_and_projection():
    keys = [str(UUID(int=n)) for n in range(1, 17)]
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            path = unquote(url.path).split("/")
            query = parse_qs(url.query)
            if path[-1] == "$metadata":
                body = metadata()
            else:
                count = path[-1] == "$count"
                entity = path[-2] if count else path[-1]
                condition = query["$filter"][0]
                fields = query.get("$select", [None])[0]
                calls.append((entity, condition, fields))
                rows = self.rows(entity, condition)
                body = (
                    str(len(rows))
                    if count
                    else json.dumps(
                        {
                            "value": [
                                {k: row[k] for k in query["$select"][0].split(",")}
                                for row in rows
                            ]
                        }
                    )
                )
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def rows(self, entity, condition):
            if entity == GOODS:
                return [
                    dict(Ref_Key=key, PLU=n, Code=n, Name="Груши", Note="Текст")
                    for n, key in enumerate(keys, 1)
                ]
            if entity == UNIT_CATALOG:
                return [{"Ref_Key": KG, "Code": "166"}]
            return [
                {
                    "Seq": n,
                    "Item": key,
                    "Price": n,
                    "Period": "2025-01-01T00:00:00Z",
                    "Характеристика_Key": EMPTY_GUID,
                    "ЕдиницаИзмерения": KG,
                    "ЕдиницаИзмерения_Type": f"StandardODATA.{UNIT_CATALOG}",
                }
                for n, key in enumerate(keys, 1)
                if key in condition
            ]

    async def fetch(url):
        profile = Profile(
            GOODS,
            "true",
            "PLU",
            "Code",
            "Name",
            None,
            "Ref_Key",
            Prices(UNF_PRICES, "Item", "Price", "Kind eq 1", "Period"),
            description_field="Note",
            shelf_life_field="ShelfLife",
            shelf_life_unit_field="Unit",
        )
        async with Infobase(url, "test", "u", "p") as db:
            return await read_catalog(
                db, profile, cutoff=datetime(2025, 1, 1, tzinfo=UTC)
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            result = asyncio.run(fetch(f"http://127.0.0.1:{server.server_port}"))
        finally:
            server.shutdown()
            worker.join()

    requests = [(GOODS, "true")]
    for batch in (keys[:15], keys[15:]):
        matches = " or ".join(f"Item eq guid'{key}'" for key in batch)
        requests.append((UNF_PRICES, f"(Kind eq 1) and ({matches})"))
    requests.append((UNIT_CATALOG, "Code eq '166'"))
    assert calls == [
        (entity, condition, selection)
        for entity, condition in requests
        for selection in (None, FIELDS[entity])
    ]
    assert result.products == [
        Product(n, n, "Груши", n * 100, description="Текст") for n in range(1, 17)
    ]
