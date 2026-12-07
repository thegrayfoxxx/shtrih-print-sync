import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from python_1c_odata import Infobase

from shtrih_print_sync.config import load_profile
from shtrih_print_sync.odata import read_catalog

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


@pytest.mark.parametrize("send_second", [True, False])
def test_catalog_does_not_stop_on_short_page(send_second: bool) -> None:
    offsets: list[int] = []

    class SourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            if url.path.endswith("/$metadata"):
                body = METADATA
            elif url.path.endswith("/$count"):
                body = "2"
            else:
                skip = int(parse_qs(url.query).get("$skip", ["0"])[0])
                offsets.append(skip)
                products = []
                if skip == 0 or send_second:
                    products.append(
                        {
                            "Ref_Key": f"product-{skip}",
                            "PLU": skip + 1,
                            "Code": skip + 1234,
                            "Description": "Яблоки",
                            "Price": "129.90",
                        }
                    )
                body = json.dumps({"value": products})
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "DeletionMark eq false",
            "name": "Description",
            "plu": "PLU",
            "code": "Code",
            "price": "Price",
        }
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()

        async def fetch_catalog():
            async with Infobase(
                f"http://127.0.0.1:{server.server_port}", "test", "u", "p"
            ) as ib:
                return await read_catalog(ib, profile)

        try:
            if send_second:
                products = asyncio.run(fetch_catalog())
                assert [
                    (product.plu, product.price_kopecks) for product in products
                ] == [
                    (1, 12990),
                    (2, 12990),
                ]
            else:
                with pytest.raises(ValueError, match="количество записей"):
                    asyncio.run(fetch_catalog())
        finally:
            server.shutdown()
            worker.join()
    assert offsets == [0, 1]
