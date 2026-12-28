"""Проверенные настройки обмена и политики профилей."""

from dataclasses import dataclass, field
from enum import StrEnum

DEFAULT_SOURCE_ID = "default"
DEFAULT_SOURCE_TIMEZONE = "Europe/Moscow"
UNF_CATALOG_ENTITY = "Catalog_Номенклатура"
UNF_DESCRIPTION_FIELD = "Комментарий"
UNF_SHELF_LIFE_FIELD = "СрокГодности"
UNF_SHELF_LIFE_UNIT_FIELD = "ЕдиницаИзмеренияСрокаГодности"
SHELF_LIFE_UNITS = frozenset({"days", "months"})
MAPPING_TECHNICAL_FIELDS = (
    "entity",
    "plu",
    "code",
    "name",
    "price",
    "product_key",
    "code_source",
    "exchange_rule",
    "description_field",
    "shelf_life_field",
    "shelf_life_unit_field",
    "shelf_life_unit",
)
MAPPING_PRICE_FIELDS = ("entity", "product_key", "value", "period")


def source_timezone(value: str | None) -> str:
    return (value or "").strip() or DEFAULT_SOURCE_TIMEZONE


@dataclass(frozen=True)
class Source:
    server: str
    publication: str
    username_env: str
    password_env: str
    timezone: str = DEFAULT_SOURCE_TIMEZONE
    title: str | None = None


@dataclass(frozen=True)
class Prices:
    entity: str
    product_key: str
    value: str
    filter: str | None
    period: str | None = None
    skip_wrong_unit: bool = False


class MissingPrice(StrEnum):
    STOP = "stop"
    SKIP = "skip"
    ZERO = "zero"


class MissingSku(StrEnum):
    STOP = "stop"
    SKIP = "skip"


class MultipleSku(StrEnum):
    STOP = "stop"
    ASSIGNED = "assigned"


@dataclass(frozen=True)
class Profile:
    entity: str
    filter: str
    plu: str | None
    code: str | None
    name: str
    price: str | None
    product_key: str | None
    prices: Prices | None
    exchange_rule: str | None = None
    shorten_names: bool = False
    sku_as_plu: bool = False
    selected_products: tuple[str, ...] | None = None
    title: str | None = None
    missing_price: MissingPrice = MissingPrice.STOP
    source_id: str = DEFAULT_SOURCE_ID
    mapping_id: str = ""
    price_kind_title: str | None = None
    excluded_products: tuple[str, ...] = ()
    allow_zero_price: bool = False
    product_groups: tuple[str, ...] = ()
    include_subgroups: bool = False
    missing_sku: MissingSku = MissingSku.STOP
    description_field: str | None = None
    shelf_life_field: str | None = None
    shelf_life_unit_field: str | None = None
    shelf_life_unit: str | None = None
    description_field_required: bool = False
    shelf_life_field_required: bool = False
    multiple_sku: MultipleSku = MultipleSku.STOP


class ScaleTransport(StrEnum):
    UDP = "udp"
    DRIVER = "driver"


DEFAULT_UDP_READ_RETRIES = 1
MAX_UDP_READ_RETRIES = 5


@dataclass(frozen=True)
class Scale:
    name: str
    host: str
    port: int
    local_port: int
    password_env: str
    profile: str
    transport: ScaleTransport = ScaleTransport.UDP
    timeout: float = 1.0
    batch_upload: bool = False
    fast_load: bool = False
    lookup_new_plu_only: bool = False
    udp_read_retries: int = DEFAULT_UDP_READ_RETRIES
    upload_descriptions: bool = False
    verify_item_code: bool = True
    verify_plu: bool = True
    verify_messages: bool = True
    upload_shelf_life: bool = True


@dataclass(frozen=True)
class ScaleGroup:
    name: str
    members: tuple[str, ...]


@dataclass(frozen=True)
class Settings:
    sources: dict[str, Source]
    profiles: dict[str, Profile]
    scales: dict[str, Scale]
    scale_groups: dict[str, ScaleGroup] = field(default_factory=dict)
    disabled_scale_errors: dict[str, str] = field(default_factory=dict)

    @property
    def source(self) -> Source:
        """Единственный источник для прежних вызовов интерфейса."""
        if len(self.sources) != 1:
            raise ValueError(
                "Свойство source доступно только при одном настроенном источнике 1С."
            )
        return next(iter(self.sources.values()))


@dataclass(frozen=True)
class LabelMapping:
    description: str | bool | None
    shelf_life: str | bool | None
    unit_field: str | None
    unit: str | None
