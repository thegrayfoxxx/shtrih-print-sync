"""Постраничное чтение с изменением данных между HTTP-запросами."""

import asyncio
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from python_1c_odata import Infobase

from shtrih_print_sync.infrastructure.odata.client import read_rows

ENTITY = "InformationRegister_Prices"
METADATA = f"""<Schema>
  <EntityType Name="Prices">
    <Key><PropertyRef Name="Item"/><PropertyRef Name="Kind"/></Key>
    <Property Name="Item" Type="Edm.Int32"/>
    <Property Name="Kind" Type="Edm.Int32"/>
    <Property Name="Price" Type="Edm.Decimal"/>
  </EntityType>
  <EntitySet Name="{ENTITY}" EntityType="Prices"/>
</Schema>"""


def price(item, kind=1, value="10.00"):
    return {"Item": item, "Kind": kind, "Price": value}


@contextmanager
def publication(initial, changed=None, *, limit=1, change_after=1):
    requests = []
    rows = initial

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            nonlocal rows
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path.endswith("/$metadata"):
                body = METADATA
            elif url.path.endswith("/$count"):
                requests.append("count")
                body = str(len(rows))
            else:
                skip = int(query.get("$skip", ["0"])[0])
                requests.append(skip)
                size = min(limit, int(query["$top"][0]))
                fields = query["$select"][0].split(",")
                page = [
                    {key: row[key] for key in fields if key in row}
                    for row in rows[skip : skip + size]
                ]
                body = json.dumps({"value": page})
                if changed is not None and skip + len(page) == change_after:
                    rows = changed
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            worker.join()


async def fetch(url):
    async with Infobase(url, "test", "u", "p") as db:
        return await read_rows(db, ENTITY, ["Price"], None)


@pytest.mark.parametrize("rows", [[], [price(1)], [price(1), price(1, 2)]])
def test_stable_composite_keys(rows):
    with publication(rows) as (url, requests):
        assert asyncio.run(fetch(url)) == rows
        expected = ["count", *range(len(rows))]
        assert requests == (expected * 2 if len(rows) > 1 else expected)


@pytest.mark.parametrize(
    "changed, reason",
    [
        ([price(1)], "количество записей"),
        ([price(1), price(1)], "повторяющийся ключ"),
        ([price(1), {"Item": 2, "Kind": 1}], "не вернула все запрошенные поля"),
    ],
)
def test_invalid_second_page_fails(changed, reason):
    with publication([price(1), price(2)], changed) as (url, _):
        with pytest.raises(ValueError, match=reason):
            asyncio.run(fetch(url))


@pytest.mark.parametrize(
    "changed",
    [
        [price(2), price(3)],
        [price(1, value="11.00"), price(2)],
        [price(1), price(2), price(3)],
    ],
    ids=["replaced", "price-changed", "grew"],
)
def test_changed_selection_is_rejected_without_retry(changed):
    with publication([price(1), price(2)], changed) as (url, requests):
        with pytest.raises(ValueError, match="изменил"):
            asyncio.run(fetch(url))
        assert requests == ["count", 0, 1, "count"] + ([0] if len(changed) == 2 else [])


def test_full_single_page_needs_no_second_read():
    rows = [price(i) for i in range(200)]
    with publication(rows, limit=200) as (url, requests):
        assert asyncio.run(fetch(url)) == rows
        assert requests == ["count", 0]


def test_change_on_last_verification_page_is_detected():
    rows = [price(i) for i in range(201)]
    changed = [*rows[:-1], price(200, value="12.00")]
    with publication(rows, changed, limit=200, change_after=201) as (url, requests):
        with pytest.raises(ValueError, match="изменил"):
            asyncio.run(fetch(url))
        assert requests == ["count", 0, 200] * 2
