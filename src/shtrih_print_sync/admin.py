"""Совместимый вход в настройки и точки подмены внешних операций."""

from .jobs import open_source, operation_lock, plan_scales, preview_catalog
from .mapping_editor import sample_mapping
from .scale import check_scale, diagnose_scale
from .settings_map import show_scale_map
from .ui.settings.page import SettingsPage

__all__ = [
    "SettingsPage",
    "check_scale",
    "diagnose_scale",
    "open_source",
    "operation_lock",
    "plan_scales",
    "preview_catalog",
    "sample_mapping",
    "show_scale_map",
]
