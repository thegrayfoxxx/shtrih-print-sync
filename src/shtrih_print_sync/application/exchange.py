"""Порядок обработки весов и остановка между устройствами."""

from collections.abc import Callable, Mapping
from functools import partial

from ..domain.settings import Scale, Settings
from .results import Action, Outcome, OutcomeStatus, PreparationResult, ScaleProgress

UNPROCESSED_MESSAGE = "Не обработано: выгрузка остановлена по запросу кассира."
type Progress = Callable[[str], None]
type DeviceOperation = Callable[
    [str, Scale, PreparationResult | None, Progress | None], Outcome
]


def run_scales(
    settings: Settings,
    keys: list[str],
    action: Action,
    catalogs: Mapping[str, PreparationResult],
    *,
    operate: DeviceOperation,
    on_progress: Progress,
    on_result: Callable[[Outcome], None],
    on_scale_progress: Callable[[ScaleProgress], None] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    total = len(keys)

    def report(key: str, index: int, message: str) -> None:
        if on_scale_progress is not None:
            on_scale_progress(ScaleProgress(key, message, index, total))

    stopped = False
    for index, key in enumerate(keys, 1):
        scale = settings.scales[key]
        if action == "sync" and not stopped and stop_requested is not None:
            stopped = stop_requested()
        if stopped:
            on_result(
                Outcome(key, scale.name, OutcomeStatus.UNPROCESSED, UNPROCESSED_MESSAGE)
            )
            continue
        on_progress(
            f"{scale.name}: {'проверка связи' if action == 'check' else 'выгрузка'}…"
        )
        progress = partial(report, key, index) if on_scale_progress else None
        on_result(operate(key, scale, catalogs.get(scale.profile), progress))
