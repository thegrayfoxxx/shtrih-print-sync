"""Совместимый интерфейс загрузки настроек технического запуска и GUI."""

import os

from .application.drafts import UNSET as UNSET
from .application.drafts import MappingDraft as MappingDraft
from .application.drafts import ProfileDraft as ProfileDraft
from .application.drafts import ScaleDraft as ScaleDraft
from .application.drafts import SourceDraft as SourceDraft
from .catalog import bounded_integer as bounded_integer
from .domain.settings import DEFAULT_SOURCE_ID as DEFAULT_SOURCE_ID
from .domain.settings import DEFAULT_UDP_READ_RETRIES as DEFAULT_UDP_READ_RETRIES
from .domain.settings import MAPPING_PRICE_FIELDS as MAPPING_PRICE_FIELDS
from .domain.settings import MAPPING_TECHNICAL_FIELDS as MAPPING_TECHNICAL_FIELDS
from .domain.settings import MAX_UDP_READ_RETRIES as MAX_UDP_READ_RETRIES
from .domain.settings import SHELF_LIFE_UNITS as SHELF_LIFE_UNITS
from .domain.settings import UNF_CATALOG_ENTITY as UNF_CATALOG_ENTITY
from .domain.settings import UNF_DESCRIPTION_FIELD as UNF_DESCRIPTION_FIELD
from .domain.settings import UNF_SHELF_LIFE_FIELD as UNF_SHELF_LIFE_FIELD
from .domain.settings import UNF_SHELF_LIFE_UNIT_FIELD as UNF_SHELF_LIFE_UNIT_FIELD
from .domain.settings import LabelMapping as LabelMapping
from .domain.settings import MissingPrice as MissingPrice
from .domain.settings import MissingSku as MissingSku
from .domain.settings import MultipleSku as MultipleSku
from .domain.settings import Prices as Prices
from .domain.settings import Profile as Profile
from .domain.settings import Scale as Scale
from .domain.settings import ScaleGroup as ScaleGroup
from .domain.settings import ScaleTransport as ScaleTransport
from .domain.settings import Settings as Settings
from .domain.settings import Source as Source
from .domain.validation import identifier as identifier
from .domain.validation import load_label_mapping as load_label_mapping
from .domain.validation import load_price_policies as load_price_policies
from .domain.validation import load_scale_groups as load_scale_groups
from .domain.validation import publication_address as publication_address
from .domain.validation import required as required
from .domain.validation import section as section
from .infrastructure.storage.config import load_settings as load_settings
from .infrastructure.storage.config import parse_settings as parse_settings
from .infrastructure.storage.decoding import iana_timezone as iana_timezone
from .infrastructure.storage.decoding import load_profile as load_profile
from .infrastructure.storage.decoding import load_scale as load_scale
from .infrastructure.storage.decoding import load_source as load_source
from .infrastructure.storage.decoding import load_timezone as load_timezone
from .infrastructure.storage.files import write_json as write_json
from .infrastructure.storage.migrations import bind_profile as bind_profile
from .infrastructure.storage.migrations import normalize_mappings as normalize_mappings
from .infrastructure.storage.migrations import normalize_sources as normalize_sources
from .infrastructure.storage.migrations import resolve_profile as resolve_profile


def secret(variable: str) -> str:
    value = os.environ.get(variable)
    if not value:
        raise ValueError(f"Не задана переменная окружения {variable}.")
    return value
