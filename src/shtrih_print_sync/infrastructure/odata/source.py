"""Запросы каталога для открытого сеанса 1С."""

from collections.abc import Mapping, Sequence
from datetime import datetime

from python_1c_odata import Infobase

from ...application import catalog
from ...domain.catalog import CatalogResult
from ...domain.groups import ProductGroup
from ...domain.settings import Prices, Profile
from ...domain.values import Row
from ..diagnostics.trace import Trace
from . import client, prices, products, unf
from .client import Queries


class ODataSource(Queries):
    """Одна открытая сессия и функция чтения для всех запросов каталога."""

    unit_type = f"StandardODATA.{prices.UNIT_CATALOG}"
    is_unf = staticmethod(prices.is_unf_price_register)

    async def products(self, profile: Profile) -> list[Row]:
        return await products.read_catalog_products(self, profile)

    async def rules(self, rule: str) -> list[Row]:
        return await unf.read_scale_rules(self, rule)

    async def skus(self, product_keys: Sequence[str]) -> list[Row]:
        return await unf.read_unf_skus(self, product_keys)

    async def assignments(self, rule: str, skus: Sequence[int]) -> list[Row]:
        return await unf.read_assignments(self, rule, skus)

    async def price_rows(
        self, source: Prices, names: Mapping[str, object]
    ) -> list[Row]:
        return await prices.read_price_rows(self, source, names)

    async def units(self) -> list[Row]:
        return await prices.read_units(self)


async def read_product_groups(
    infobase: Infobase, entity: str, name: str
) -> list[ProductGroup]:
    return await products.read_product_groups(
        ODataSource(infobase, client.read_rows), entity, name
    )


async def read_catalog(
    infobase: Infobase,
    profile: Profile,
    *,
    trace: Trace | None = None,
    timezone: str | None = None,
    cutoff: datetime | None = None,
) -> CatalogResult:
    return await catalog.read_catalog(
        ODataSource(infobase, client.read_rows),
        profile,
        trace=trace,
        timezone=timezone,
        cutoff=cutoff,
    )
