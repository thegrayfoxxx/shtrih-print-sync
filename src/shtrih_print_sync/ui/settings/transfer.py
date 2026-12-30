from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QLabel,
    QWidget,
)

from ...application.settings_service import SettingsService
from ...application.transfer import ImportReview
from ...domain.settings import DEFAULT_SOURCE_ID
from ...infrastructure.jobs import describe_error
from ...infrastructure.storage.transfer import export_settings, read_versioned_export
from ..widgets.icons import icon_button
from .forms import FormTools
from .sources import Sources


def profile_title(key: str, entry: Mapping[str, object]) -> str:
    title = entry.get("title")
    return title.strip() if isinstance(title, str) and title.strip() else key


def scale_title(key: str, entry: Mapping[str, object]) -> str:
    name = entry.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else key


def scale_address(entry: Mapping[str, object]) -> str:
    return f"{entry.get('host', '—')}:{entry.get('port', 1111)}"


class Transfer(FormTools):
    def __init__(
        self,
        *,
        service: SettingsService,
        persist: Callable[..., None],
        saved: Callable[[str], None],
        set_error: Callable[[QLabel, str], None],
        profile_title: Callable[[str], str],
        reset_forms: Callable[[], None],
        directory: Path,
        status: QLabel,
        operation_error: QLabel,
        dialog_parent: QWidget,
        request_secrets: Callable[..., bool],
        open_section: Callable[[str], None],
        sources: Sources,
    ) -> None:
        self.service = service
        self.persist = persist
        self.saved = saved
        self.set_error = set_error
        self.profile_title = profile_title
        self.reset_forms = reset_forms
        self.directory = directory
        self.status = status
        self.operation_error = operation_error
        self.dialog_parent = dialog_parent
        self.request_secrets = request_secrets
        self.open_section = open_section
        self.sources = sources

    def _build_transfer_panel(self) -> QFrame:
        panel, layout = self._panel("Перенос настроек")
        hint = QLabel(
            "Файл содержит настройки 1С, ассортименты, весы и группы. "
            "При импорте проверьте адреса и заново введите учётные данные. "
            "Применение файла заменяет настройки выгрузки на этой кассе."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._export_button = icon_button("Экспорт без паролей…", "export")
        self._import_button = icon_button("Проверить и импортировать…", "view")
        self._export_button.clicked.connect(self._export_configuration)
        self._import_button.clicked.connect(self._import_configuration)
        layout.addWidget(self._export_button)
        layout.addWidget(self._import_button)
        return panel

    def _export_configuration(self) -> None:
        if not self._export_button.isEnabled():
            return
        filename, _ = QFileDialog.getSaveFileName(
            self.dialog_parent,
            "Экспорт настроек",
            "shtrih-settings.json",
            "Настройки (*.json)",
        )
        if not filename:
            return
        self.set_error(self.operation_error, "")
        try:
            path = Path(filename).resolve()
            if path.parent == self.directory.resolve():
                raise ValueError("Выберите папку вне рабочих файлов программы.")
            export_settings(self.service.storage.read(), path)
        except (OSError, ValueError) as error:
            self.set_error(self.operation_error, describe_error(error))
            return
        self.status.setText("Настройки выгрузки экспортированы без учётных данных.")

    def _import_configuration(self) -> None:
        if not self._import_button.isEnabled():
            return
        filename, _ = QFileDialog.getOpenFileName(
            self.dialog_parent, "Импорт настроек", "", "Настройки (*.json)"
        )
        if not filename:
            return
        self.set_error(self.operation_error, "")
        path = Path(filename)
        try:
            review = ImportReview.from_export(*read_versioned_export(path))
        except (OSError, ValueError) as error:
            self.set_error(self.operation_error, describe_error(error))
            return
        if self.request_secrets(
            "Проверка импорта",
            f"Файл: {path.name}\n{self._review_message(review)}",
            self._credential_fields(review),
            "Заменить настройки",
            lambda values: review.apply(self.service, values, self.persist),
        ):
            self.reset_forms()
            self.saved("Настройки импортированы. Начните с проверки подключения к 1С.")
            self.open_section("source")

    def _review_message(self, review: ImportReview) -> str:
        sources, profiles, scales = review.sources, review.profiles, review.scales
        groups, disabled_errors = review.groups, review.disabled_errors
        lines: list[str] = [
            "Импорт заменит настройки. Расписания не входят в файл. После замены проверьте их привязки."
        ]
        if review.legacy:
            lines.append(
                "Файл старого формата (версия 1): его единственный источник "
                f"будет сохранён как «{DEFAULT_SOURCE_ID}»."
            )
        lines.append("Источники 1С:")
        for key, entry in sources.items():
            title = self.sources._source_entry_title(key, entry)
            address = str(entry.get("url", "")).strip() or "адрес не указан"
            old = self.service.sources.get(key)
            if not isinstance(old, dict):
                lines.append(f"  + новый «{title}» ({key}): {address}")
            else:
                old_address = str(old.get("url", "")).strip() or "адрес не указан"
                if old_address != address:
                    lines.append(
                        f"  ~ замена «{title}» ({key}): {old_address} → {address}"
                    )
                else:
                    lines.append(
                        f"  ~ замена «{title}» ({key}): {address} (адрес без изменений)"
                    )
        for key in self.service.sources:
            if key not in sources:
                lines.append(
                    f"  - удаляется источник «{self.sources._source_title(key)}» ({key})"
                )
        lines.append("Ассортимент:")
        for key, entry in profiles.items():
            title = profile_title(key, entry)
            source_id = str(entry.get("source", "")).strip() or DEFAULT_SOURCE_ID
            old = self.service.profiles.get(key)
            if not isinstance(old, dict):
                lines.append(f"  + новый «{title}» ({key}) · источник {source_id}")
            else:
                old_source = self.sources._profile_source_key(key)
                note = f" · источник {source_id}"
                if old_source != source_id:
                    note += f" (был {old_source})"
                lines.append(f"  ~ замена «{title}» ({key}){note}")
        for key in self.service.profiles:
            if key not in profiles:
                lines.append(
                    f"  - удаляется ассортимент «{self.profile_title(key)}» ({key})"
                )
        lines.append("Весы:")
        for key, entry in scales.items():
            if key in disabled_errors:
                lines.append(
                    f"  Внимание: весы «{key}» отключены. Исправьте перед включением: {disabled_errors[key]}"
                )
            title = scale_title(key, entry)
            address = scale_address(entry)
            old = self.service.scales.get(key)
            if not isinstance(old, dict):
                lines.append(f"  + новые «{title}» ({key}): {address}")
            else:
                old_address = scale_address(old)
                if old_address != address:
                    lines.append(
                        f"  ~ замена «{title}» ({key}): {old_address} → {address}"
                    )
                else:
                    lines.append(
                        f"  ~ замена «{title}» ({key}): {address} (адрес без изменений)"
                    )
        if not scales:
            lines.append("  (нет весов)")
        for key, entry in self.service.scales.items():
            if key not in scales:
                name = (
                    str(entry.get("name", key)).strip() or key
                    if isinstance(entry, dict)
                    else key
                )
                lines.append(f"  - удаляются «{name}» ({key})")
        if groups:
            lines.append(
                "Группы весов: "
                + ", ".join(
                    f"{group.get('name', key)} ({key})" for key, group in groups.items()
                )
                + "."
            )
        lines.append(
            "После подтверждения файл полностью заменит настройки выгрузки. "
            "Введите учётные данные для этой кассы."
        )
        return "\n".join(lines)

    def _credential_fields(self, review: ImportReview) -> list[tuple[str, bool]]:
        fields: list[tuple[str, bool]] = []
        for key, entry in review.sources.items():
            title = self.sources._source_entry_title(key, entry)
            address = str(entry.get("url", "")).strip() or "адрес не указан"
            fields.append((f"Логин 1С «{title}» ({address})", False))
            fields.append((f"Пароль 1С «{title}» ({address})", True))
        for key, entry in review.scales.items():
            title = scale_title(key, entry)
            fields.append((f"Пароль весов «{title}» ({scale_address(entry)})", True))
        return fields
