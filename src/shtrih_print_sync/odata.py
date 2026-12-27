"""Совместимый интерфейс чтения 1С. Сеанс передаёт вызывающий код."""

from collections.abc import Mapping, Sequence
from datetime import datetime

from python_1c_odata import Infobase

from .application import catalog
from .config import MissingPrice as MissingPrice
from .config import MissingSku as MissingSku
from .config import MultipleSku, Prices, Profile, iana_timezone
from .diagnostics import Trace
from .domain import pricing
from .domain.catalog import CatalogIssue as CatalogIssue
from .domain.catalog import CatalogResult as CatalogResult
from .domain.catalog import CatalogValidationError as CatalogValidationError
from .domain.catalog import IssueCode as IssueCode
from .domain.catalog import Product as Product
from .domain.catalog import validate_catalog as validate_catalog
from .domain.groups import ProductGroup as ProductGroup
from .domain.groups import product_group_paths as product_group_paths
from .domain.groups import products_in_groups as products_in_groups
from .domain.groups import resolve_groups as resolve_groups
from .domain.labels import LABEL_NAME_LENGTH as LABEL_NAME_LENGTH
from .domain.labels import MAX_SHELF_LIFE_DAYS as MAX_SHELF_LIFE_DAYS
from .domain.labels import label_description as label_description
from .domain.labels import label_lines as label_lines
from .domain.labels import shelf_life_days as shelf_life_days
from .domain.pricing import price_to_kopecks as price_to_kopecks
from .domain.products import validate_products as validate_products
from .domain.unf import sku_codes as sku_codes
from .domain.values import EMPTY_GUID as EMPTY_GUID
from .domain.values import Row as Row
from .domain.values import bounded_integer as bounded_integer
from .domain.values import product_key as product_key
from .infrastructure.odata import client, products
from .infrastructure.odata.client import entity_metadata as entity_metadata
from .infrastructure.odata.prices import UNF_PRICE_FIELDS as UNF_PRICE_FIELDS
from .infrastructure.odata.prices import UNF_PRICES as UNF_PRICES
from .infrastructure.odata.prices import UNIT_CATALOG as UNIT_CATALOG
from .infrastructure.odata.prices import is_unf_price_register as is_unf_price_register
from .infrastructure.odata.prices import unf_price_problem as unf_price_problem
from .infrastructure.odata.products import GROUP_FIELDS as GROUP_FIELDS
from .infrastructure.odata.products import UNF_CATALOG as UNF_CATALOG
from .infrastructure.odata.products import UNF_DESCRIPTION as UNF_DESCRIPTION
from .infrastructure.odata.products import UNF_SHELF_LIFE as UNF_SHELF_LIFE
from .infrastructure.odata.products import UNF_SHELF_LIFE_UNIT as UNF_SHELF_LIFE_UNIT
from .infrastructure.odata.products import (
    has_product_hierarchy as has_product_hierarchy,
)
from .infrastructure.odata.source import ODataSource
from .infrastructure.odata.unf import SCALE_RULE_TYPE as SCALE_RULE_TYPE
from .infrastructure.odata.unf import UNF_PLU as UNF_PLU
from .infrastructure.odata.unf import UNF_RULES as UNF_RULES
from .infrastructure.odata.unf import UNF_SKU as UNF_SKU

PAGE_SIZE = client.DEFAULT_PAGE_SIZE


def local_price_period(value: datetime, timezone: str, raw: str) -> datetime:
    return pricing.local_price_period(value, iana_timezone(timezone), raw)


def price_period(value: object, *, timezone: str | None = None) -> datetime:
    return pricing.price_period(value, timezone=timezone, zone_for=iana_timezone)


async def read_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
    *,
    optional_fields: Sequence[tuple[str, ...]] = (),
) -> list[Row]:
    if PAGE_SIZE == client.DEFAULT_PAGE_SIZE:
        return await client.read_rows(
            infobase, entity, fields, odata_filter, optional_fields=optional_fields
        )
    return await client.read_rows(
        infobase,
        entity,
        fields,
        odata_filter,
        optional_fields=optional_fields,
        page_size=PAGE_SIZE,
    )


async def read_matching_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
    matches: Sequence[str],
    *,
    optional_fields: Sequence[tuple[str, ...]] = (),
) -> list[Row]:
    return await ODataSource(infobase, read_rows).matching(
        entity, fields, odata_filter, matches, optional_fields=optional_fields
    )


async def read_scale_rules(infobase: Infobase, rule: str) -> list[Row]:
    return await ODataSource(infobase, read_rows).rules(rule)


async def read_unf_skus(infobase: Infobase, product_keys: Sequence[str]) -> list[Row]:
    return await ODataSource(infobase, read_rows).skus(product_keys)


async def read_unf_codes(
    infobase: Infobase,
    names: Mapping[str, str],
    rule: str,
    *,
    fixed: bool,
    multiple_sku: MultipleSku = MultipleSku.ASSIGNED,
) -> tuple[dict[str, tuple[int, int]], list[CatalogIssue]]:
    return await catalog.read_unf_codes(
        ODataSource(infobase, read_rows),
        names,
        rule,
        fixed=fixed,
        multiple_sku=multiple_sku,
    )


async def read_prices(
    infobase: Infobase,
    source: Prices,
    names: Mapping[str, object],
    *,
    timezone: str | None = None,
    cutoff: datetime | None = None,
    issues: list[CatalogIssue] | None = None,
    future_only: set[str] | None = None,
    effective_periods: dict[str, datetime] | None = None,
) -> tuple[dict[str, object], set[str]]:
    return await catalog.read_prices(
        ODataSource(infobase, read_rows),
        source,
        names,
        timezone=timezone,
        cutoff=cutoff,
        issues=issues,
        future_only=future_only,
        effective_periods=effective_periods,
    )


async def read_catalog_products(
    infobase: Infobase, profile: Profile, issues: list[CatalogIssue]
) -> list[Row]:
    return await catalog.read_catalog_products(
        ODataSource(infobase, read_rows), profile, issues
    )


async def read_product_groups(
    infobase: Infobase, entity: str, name: str
) -> list[ProductGroup]:
    return await products.read_product_groups(
        ODataSource(infobase, read_rows), entity, name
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
        ODataSource(infobase, read_rows),
        profile,
        trace=trace,
        timezone=timezone,
        cutoff=cutoff,
    )
