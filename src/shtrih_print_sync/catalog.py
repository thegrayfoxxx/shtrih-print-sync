"""Совместимый интерфейс моделей и проверок каталога."""

from .domain.catalog import CatalogIssue as CatalogIssue
from .domain.catalog import CatalogResult as CatalogResult
from .domain.catalog import CatalogSummary as CatalogSummary
from .domain.catalog import CatalogValidationError as CatalogValidationError
from .domain.catalog import IssueCode as IssueCode
from .domain.catalog import Product as Product
from .domain.catalog import validate_catalog as validate_catalog
from .domain.labels import LABEL_LINE_LENGTH as LABEL_LINE_LENGTH
from .domain.labels import LABEL_NAME_LENGTH as LABEL_NAME_LENGTH
from .domain.labels import MAX_SHELF_LIFE_DAYS as MAX_SHELF_LIFE_DAYS
from .domain.labels import label_lines as label_lines
from .domain.pricing import price_to_kopecks as price_to_kopecks
from .domain.values import bounded_integer as bounded_integer
