"""Совместимый интерфейс обмена с весами."""

from collections.abc import Callable
from contextlib import ExitStack

from shtrih_print_sdk import ScaleClient

from .application.results import UploadResult, WritePlanEntry
from .catalog import Product
from .config import Scale
from .diagnostics import Trace
from .infrastructure.scales import client as scale_client
from .infrastructure.scales import preflight, upload
from .infrastructure.scales.client import (
    PluConflict as PluConflict,
)
from .infrastructure.scales.client import (
    ScaleError as ScaleError,
)
from .infrastructure.scales.client import (
    check_item_code as check_item_code,
)
from .infrastructure.scales.client import (
    describe_sdk_error as describe_sdk_error,
)
from .infrastructure.scales.client import (
    open_scale as open_scale,
)
from .infrastructure.scales.client import (
    read_matching_plu as read_matching_plu,
)
from .infrastructure.scales.client import (
    scale_step as scale_step,
)
from .infrastructure.scales.descriptions import (
    check_description as check_description,
)
from .infrastructure.scales.descriptions import (
    description_lines as description_lines,
)
from .infrastructure.scales.descriptions import (
    write_descriptions as write_descriptions,
)
from .infrastructure.scales.records import CheckedRecord as CheckedRecord
from .infrastructure.scales.records import planned_product as planned_product
from .infrastructure.scales.upload import UploadError as UploadError
from .infrastructure.scales.upload import write_failure as write_failure


def check_scale(scale: Scale, password: str, *, trace: Trace | None = None) -> int:
    return scale_client.check_scale(scale, password, trace=trace, opener=open_scale)


def diagnose_scale(
    scale: Scale, password: str, plu: int, *, trace: Trace | None = None
) -> str:
    return scale_client.diagnose_scale(
        scale, password, plu, trace=trace, opener=open_scale
    )


def open_checked_scale(
    session: ExitStack,
    scale: Scale,
    password: str,
    products: list[Product],
    trace: Trace | None,
    *,
    on_progress: Callable[[str], None] | None = None,
    collect_conflicts: bool = False,
) -> tuple[ScaleClient, list[CheckedRecord]]:
    return preflight.open_checked_scale(
        session,
        scale,
        password,
        products,
        trace,
        on_progress=on_progress,
        collect_conflicts=collect_conflicts,
        opener=open_scale,
    )


def fast_load_mode(
    session: ExitStack,
    client: ScaleClient,
    scale: Scale,
    password: str,
    trace: Trace | None,
):
    return scale_client.fast_load_mode(
        session, client, scale, password, trace, opener=open_scale
    )


def plan_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[WritePlanEntry, ...]:
    """Сверить записи с весами, не включая быструю загрузку и не записывая ПЛУ."""
    return preflight.plan_scale(
        scale,
        password,
        products,
        trace=trace,
        on_progress=on_progress,
        opener=open_scale,
    )


def upload_scale(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> UploadResult:
    return upload.upload_scale(
        scale,
        password,
        products,
        opener=open_scale,
        trace=trace,
        batch=False,
        on_progress=on_progress,
    )


def upload_scale_batch(
    scale: Scale,
    password: str,
    products: list[Product],
    *,
    trace: Trace | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> UploadResult:
    return upload.upload_scale(
        scale,
        password,
        products,
        opener=open_scale,
        trace=trace,
        batch=True,
        on_progress=on_progress,
    )
