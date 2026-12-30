"""Проверка обновлений, загрузка и передача управления установщику."""

import asyncio
import sqlite3
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from time import monotonic, time

from filelock import Timeout
from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import (
    QDesktopServices,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from ..application.updates import InstallConditions
from ..infrastructure.jobs import unexpected_error
from ..infrastructure.storage.automation import AutomationStore
from ..infrastructure.storage.files import operation_lock
from ..infrastructure.updates.package import (
    UpdateProgress,
    cleanup_old_installers,
    download_update,
    verify_downloaded_update,
)
from ..infrastructure.updates.preferences import load_update_preferences
from ..infrastructure.updates.releases import (
    LATEST_RELEASE_URL,
    VERSION,
    CachedReleaseCheck,
    ReleaseCheck,
    Update,
    UpdateCheckError,
    check_for_update,
    load_cached_check,
    read_release_notes,
    save_cached_check,
)
from ..infrastructure.updates.windows import (
    LAUNCH_ERROR,
    check_update_handoff,
    installer_target,
    launch_installer,
    save_update_handoff,
)
from .settings.page import SettingsPage
from .widgets.icons import icon_button
from .widgets.operator import announce, label
from .widgets.report import ReportStack

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
AUTO_INSTALL_GRACE_SECONDS = 30


class UpdateController:
    def __init__(
        self,
        parent: QMainWindow,
        settings: SettingsPage,
        directory: Path,
        version: str | None,
        conditions: Callable[[], InstallConditions],
        pages: QWidget,
    ):
        self.parent = parent
        self.settings = settings
        self._version = version
        self.conditions = conditions
        self.update_notice = QFrame()
        self.update_notice.setObjectName("panel")
        update_layout = QVBoxLayout(self.update_notice)
        update_heading = QHBoxLayout()
        self.update_message = label("")
        update_heading.addWidget(self.update_message, 1)
        update_layout.addLayout(update_heading)
        self.update_wait = label("", "subtitle")
        self.update_wait.hide()
        update_layout.addWidget(self.update_wait)
        self.update_progress = QProgressBar()
        self.update_progress.setRange(0, 100)
        self.update_progress.setTextVisible(False)
        self.update_progress.setFixedHeight(5)
        self.update_progress.hide()
        update_layout.addWidget(self.update_progress)
        update_actions = QHBoxLayout()
        self.update_install = icon_button(
            "Установить и перезапустить", "export", "primaryButton"
        )
        self.update_install.clicked.connect(self.install_update)
        update_actions.addWidget(self.update_install)
        self.update_release = icon_button(
            "Открыть страницу релиза", "external", "secondaryButton"
        )
        self.update_release.clicked.connect(self.open_update_release)
        update_heading.addWidget(self.update_release)
        self.update_notes = icon_button("Что нового…", "view")
        self.update_notes.clicked.connect(self.show_release_notes)
        update_actions.addWidget(self.update_notes)
        self.update_later = icon_button("Позже", "later", "secondaryButton")
        self.update_later.setToolTip(
            "Скрыть это обновление до перезапуска. Установить вручную можно в настройках."
        )
        self.update_later.clicked.connect(self.defer_update)
        update_actions.addWidget(self.update_later)
        update_actions.addStretch(1)
        update_layout.addLayout(update_actions)
        self.reports = ReportStack(pages, "Изменения в новой версии", self.update_notes)
        self.reports.returned.connect(self.refresh)
        self._notes_text = self.reports.text
        update_wrapper = QVBoxLayout()
        update_wrapper.setContentsMargins(26, 12, 26, 0)
        update_wrapper.addWidget(self.update_notice)
        self.layout = update_wrapper
        self.update_notice.hide()
        self._data_directory = directory
        self._update_preferences = load_update_preferences(self._data_directory)
        self._install_target = installer_target()
        if self._install_target is not None and self._version is not None:
            cleanup_old_installers(self._data_directory, self._version)
        self._update: Update | None = None
        self._updates_closed = False
        self._update_job: Future[ReleaseCheck] | None = None
        self._notes_job: Future[str] | None = None
        self._check_started = 0.0
        self._download_job: Future[Path] | None = None
        self._download_events: SimpleQueue[UpdateProgress] = SimpleQueue()
        self._downloaded_installer: Path | None = None
        self._verifying_installer = False
        self._manual_install = False
        self._confirmed_retry_loss: tuple[str, int] | None = None
        self._deferred_version: str | None = None
        self._failed_update: str | None = None
        self._handoff_note = ""
        self._handoff_unreadable = False
        if self._install_target is not None and self._version is not None:
            try:
                self._failed_update, self._handoff_note = check_update_handoff(
                    self._data_directory, self._version
                )
            except ValueError as error:
                self._handoff_unreadable = True
                self._handoff_note = str(error)
        self._auto_install_after = 0.0
        self._update_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="updates"
        )
        self._update_timer = QTimer(parent)
        self._update_timer.setInterval(100)
        self._update_timer.timeout.connect(self.collect_update)
        self._background_update_timer = QTimer(parent)
        self._background_update_timer.timeout.connect(self.check_background_updates)
        self._install_timer = QTimer(parent)
        self._install_timer.setInterval(1000)
        self._install_timer.timeout.connect(self.try_install_update)
        self.settings.set_installed_version(self._version)
        if self._handoff_note:
            self.settings.set_update_status(self._handoff_note)
            self.settings.set_update_diagnostics(self._handoff_note)
        self.settings.set_can_auto_install(self._install_target is not None)
        self.settings.update_requested.connect(self.check_updates)
        self.settings.install_requested.connect(self.install_update)
        self.settings.release_requested.connect(self.open_update_release)
        self.settings.release_notes_requested.connect(self.show_release_notes)
        self.settings.update_preferences_saved.connect(self.start_update_checks)

    def start_update_checks(self) -> None:
        self._update_preferences = load_update_preferences(self._data_directory)
        if self._update_preferences.background:
            self.check_background_updates()
        else:
            self._background_update_timer.stop()
        self.refresh()

    def check_background_updates(self) -> None:
        if self._updates_closed or not self._update_preferences.background:
            self._background_update_timer.stop()
            return
        self._background_update_timer.start(UPDATE_CHECK_INTERVAL_MS)
        if self._update_job is not None or self._download_job is not None:
            return
        cached = load_cached_check(self._data_directory)
        now = time()
        interval = UPDATE_CHECK_INTERVAL_MS / 1000
        if (
            cached is not None
            and self._version
            and VERSION.fullmatch(self._version)
            and now - interval < cached.checked_at <= now
        ):
            remaining_ms = int((cached.checked_at + interval - now) * 1000)
            self._background_update_timer.start(max(1, remaining_ms))
            self._show_update_check(cached, reused=True)
            self.refresh()
            return
        self.check_updates()

    def check_updates(self) -> None:
        if (
            self._updates_closed
            or self._update_job is not None
            or self._download_job is not None
        ):
            return
        if not self._version or not VERSION.fullmatch(self._version):
            message = "Не удалось определить текущую версию."
            self.settings.set_update_status(message)
            self._report_update_check(message, checked_at=int(time()))
            return
        self._check_started = monotonic()
        self.settings.set_update_status("Проверяем обновления…", checking=True)
        self._update_job = self._update_executor.submit(
            asyncio.run, check_for_update(self._version)
        )
        self._update_timer.start()

    def _show_update_check(
        self,
        check: CachedReleaseCheck,
        *,
        duration: float | None = None,
        reused: bool = False,
    ) -> None:
        assert self._version is not None
        update = check.release.update_for(self._version)
        if update != self._update:
            # Запущенные задачи могут завершиться позже. Их результаты и очередь
            # прогресса относятся только к предыдущему выпуску.
            self._download_events = SimpleQueue()
            self._download_job = None
            self._notes_job = None
            self._verifying_installer = False
            self._downloaded_installer = None
            self._manual_install = False
            self._confirmed_retry_loss = None
            self._auto_install_after = 0.0
            self._notes_text.clear()
            self.reports.return_to_list()
        self._update = update
        if update is None:
            message = "Новых стабильных версий нет."
            self.settings.set_update_status(message)
        else:
            message = (
                self._handoff_note
                if self._handoff_unreadable
                or (update.version == self._failed_update and self._handoff_note)
                else f"Доступна версия {update.version}."
            )
            self._update_message(message)
        self._report_update_check(
            message,
            checked_at=check.checked_at,
            http_status=check.release.http_status,
            duration=duration,
            reused=reused,
        )

    def _report_update_check(
        self,
        message: str,
        *,
        checked_at: int,
        http_status: int | None = None,
        duration: float | None = None,
        reused: bool = False,
    ) -> None:
        lines = [
            "Проверка обновлений",
            f"Адрес: {LATEST_RELEASE_URL}",
            f"Текущая версия: {self._version or 'не определена'}",
            f"Время: {datetime.fromtimestamp(checked_at).astimezone().isoformat(timespec='seconds')}",
            f"Результат: {message}",
        ]
        if http_status is not None:
            lines.append(f"HTTP: {http_status}")
        if duration is not None:
            lines.append(f"Длительность: {duration:.2f} с")
        if reused:
            lines.append("Использован результат предыдущей успешной проверки.")
        if self._handoff_note and self._handoff_note != message:
            lines.append(self._handoff_note)
        self.settings.set_update_diagnostics("\n".join(lines))

    def collect_update(self) -> None:
        if self._updates_closed:
            return
        notes = self._notes_job
        if notes is not None and notes.done():
            self._notes_job = None
            try:
                body = notes.result()
            except UpdateCheckError as error:
                body = f"Не удалось загрузить список изменений.\n{error}"
            except Exception as error:
                body = unexpected_error("Загрузка списка изменений", error)
            if self.reports.report.isVisible() and self.reports.pending is None:
                self._notes_text.setPlainText(
                    body or "Для этой версии список изменений не опубликован."
                )
        job = self._update_job
        if job is not None and job.done():
            self._update_job = None
            checked_at = int(time())
            duration = monotonic() - self._check_started
            try:
                release = job.result()
            except Exception as error:
                if isinstance(error, UpdateCheckError):
                    message = str(error)
                    http_status = error.http_status
                else:
                    message = unexpected_error("Проверка обновлений", error)
                    http_status = None
                self.settings.set_update_status(message)
                self._report_update_check(
                    message,
                    checked_at=checked_at,
                    http_status=http_status,
                    duration=duration,
                )
            else:
                check = CachedReleaseCheck(checked_at, release)
                try:
                    save_cached_check(self._data_directory, check)
                except OSError:
                    pass
                if self._background_update_timer.isActive():
                    self._background_update_timer.start(UPDATE_CHECK_INTERVAL_MS)
                self._show_update_check(check, duration=duration)

        download = self._download_job
        download_finished = download is not None and download.done()
        while True:
            try:
                progress = self._download_events.get_nowait()
            except Empty:
                break
            self._show_download_progress(progress)
        if download is not None and download_finished:
            self._download_job = None
            verifying = self._verifying_installer
            self._verifying_installer = False
            try:
                path = download.result()
            except UpdateCheckError as error:
                self._mark_update_failed(str(error))
            except OSError:
                self._mark_update_failed(
                    "Не удалось прочитать или сохранить установщик. Проверьте доступ к папке и свободное место."
                )
            except Exception as error:
                stage = "Проверка установщика" if verifying else "Загрузка установщика"
                self._mark_update_failed(unexpected_error(stage, error))
            else:
                self._downloaded_installer = path
                if verifying:
                    self._launch_verified_update(path)
                    if not self.parent.isVisible():
                        return
                else:
                    self._auto_install_after = monotonic() + AUTO_INSTALL_GRACE_SECONDS
                    self._update_message("Установщик готов.")

        if (
            self._update_job is None
            and self._download_job is None
            and self._notes_job is None
        ):
            self._update_timer.stop()
        self.refresh()

    def _auto_install_enabled(self) -> bool:
        return (
            self._update is not None
            and self._install_target is not None
            and self._update_preferences.background
            and self._update_preferences.auto_install
            and not self._handoff_unreadable
            and self._update.version
            not in (self._deferred_version, self._failed_update)
        )

    def refresh(self) -> None:
        if self._updates_closed:
            return
        available = self._update is not None
        conditions = self.conditions()
        enabled = (
            available and not conditions.exchanging and not conditions.settings_busy
        )
        notice = (
            self._update is not None and self._update.version != self._deferred_version
        )
        can_install = available and self._install_target is not None
        install_enabled = (
            can_install
            and enabled
            and not conditions.dirty
            and not conditions.awaiting_confirmation
            and self._download_job is None
            and self._update_job is None
        )
        self.update_notice.setVisible(notice and not self.reports.currentIndex())
        self.update_install.setVisible(can_install)
        self.update_install.setEnabled(install_enabled)
        self.update_release.setVisible(
            not can_install
            or self._failed_update is not None
            or self._handoff_unreadable
        )
        self.update_release.setEnabled(enabled)
        notes_available = enabled and self._notes_job is None
        self.update_notes.setEnabled(notes_available)
        context = ""
        if available and not notice:
            context = "Это обновление отложено до перезапуска."
            context += (
                " Здесь его можно установить вручную."
                if can_install
                else " Страницу релиза можно открыть вручную."
            )
        elif can_install and self._download_job is None:
            reason = self._install_wait_reason(
                protect_retry=self._manual_install or self._auto_install_enabled()
            )
            if reason:
                context = f"Установка ждёт: {reason}."
        self.update_wait.setText(context)
        self.update_wait.setVisible(bool(context) and notice)
        self.settings.set_update_install(available=can_install, enabled=install_enabled)
        self.settings.set_update_context(context, notes_available=notes_available)
        if self._manual_install or self._auto_install_enabled():
            if not self._install_timer.isActive():
                self._install_timer.start()
        else:
            self._install_timer.stop()

    def _show_download_progress(self, progress: UpdateProgress) -> None:
        message = progress.message
        percent = None
        if progress.received is not None and progress.total:
            percent = progress.received * 100 // progress.total
            mib = 1024 * 1024
            downloaded = f"{progress.received / mib:.1f}".replace(".", ",")
            total = f"{progress.total / mib:.1f}".replace(".", ",")
            message = f"Скачиваем установщик: {percent}% ({downloaded} из {total} МиБ)"
        self._update_message(message, checking=True, percent=percent)

    def _update_message(
        self, message: str, *, checking: bool = False, percent: int | None = None
    ) -> None:
        if self.update_message.text() != message:
            self.update_message.setText(message)
        if percent is not None:
            self.update_progress.setValue(percent)
        self.update_progress.setVisible(percent is not None)
        self.settings.set_update_status(message, checking=checking, percent=percent)

    def defer_update(self) -> None:
        if self._update is None:
            return
        self._deferred_version = self._update.version
        self._manual_install = False
        self.refresh()
        announce(
            self.parent,
            "Обновление отложено до перезапуска. Оно доступно в настройках.",
        )

    def show_release_notes(self) -> None:
        update = self._update
        if self._updates_closed or update is None or self._notes_job is not None:
            return
        self.reports.title.setText(f"Что нового в версии {update.version}")
        self.reports.origin = (
            self.settings.maintenance._release_notes
            if self.settings.maintenance._release_notes.hasFocus()
            else self.update_notes
        )
        self.reports.show_report("Загружаем список изменений…")
        self._notes_job = self._update_executor.submit(
            asyncio.run, read_release_notes(update)
        )
        self._update_timer.start()
        self.refresh()

    def install_update(self) -> None:
        update = self._update
        if self._updates_closed or update is None or self._install_target is None:
            return
        retry = self.conditions().retry
        if retry is not None:
            self._manual_install = False
            self._confirmed_retry_loss = None

            def approved():
                if (
                    self._updates_closed
                    or self._update != update
                    or self.conditions().retry != retry
                ):
                    return
                self._begin_install()

            self.reports.origin = self.update_install
            self.reports.ask(
                "Установка обновления",
                "После перезапуска повторить выгрузку на весы с ошибками "
                "по подготовленным ценам будет нельзя. Потребуется заново "
                "прочитать данные из 1С.\n\nУстановить обновление сейчас?",
                "Установить сейчас",
                approved,
            )
            self.refresh()
            return
        self._begin_install()

    def _begin_install(self):
        self._confirmed_retry_loss = self.conditions().retry
        self._manual_install = True
        self._deferred_version = None
        self._failed_update = None
        self.try_install_update()
        if self.parent.isVisible():
            self.refresh()

    def try_install_update(self) -> None:
        update, target = self._update, self._install_target
        if (
            self._updates_closed
            or update is None
            or target is None
            or self._download_job is not None
            or self._update_job is not None
            or not (self._manual_install or self._auto_install_enabled())
        ):
            return
        waiting = self._install_wait_reason()
        if waiting:
            self.refresh()
            return
        if self._downloaded_installer is None:
            self._update_message(
                f"Получаем данные обновления {update.version}…", checking=True
            )
            self._download_job = self._update_executor.submit(
                asyncio.run,
                download_update(
                    update, self._data_directory, on_progress=self._download_events.put
                ),
            )
            self._update_timer.start()
            self.refresh()
            return
        if not self._manual_install and monotonic() < self._auto_install_after:
            return
        try:
            with operation_lock("exchange"):
                pass
        except Timeout:
            self._update_message(
                "Обновление готово. Дождёмся окончания обмена с весами."
            )
            return
        except OSError:
            self._mark_update_failed("Не удалось подготовить запуск установщика.")
            self.refresh()
            return
        self._update_message("Перепроверяем установщик перед запуском…", checking=True)
        self._verifying_installer = True
        self._download_job = self._update_executor.submit(
            asyncio.run, verify_downloaded_update(update, self._data_directory)
        )
        self._update_timer.start()
        self.refresh()

    def _launch_verified_update(self, installer: Path) -> None:
        target, update = self._install_target, self._update
        if (
            self._updates_closed
            or target is None
            or update is None
            or self._version is None
            or not (self._manual_install or self._auto_install_enabled())
        ):
            self._update_message("Обновление готово. Установка отложена.")
            return
        if self._install_wait_reason():
            self.refresh()
            return
        try:
            with operation_lock("exchange"):
                try:
                    save_update_handoff(
                        self._data_directory, self._version, update.version
                    )
                except OSError:
                    self._handoff_note = (
                        "Не удалось сохранить отметку обновления. Проверьте доступ к "
                        "папке и свободное место или установите обновление вручную со страницы релизов."
                    )
                    self._mark_update_failed(self._handoff_note)
                    return
                self._handoff_unreadable = False
                self._update_message("Запускаем установщик…")
                try:
                    launch_installer(installer, target)
                except (OSError, RuntimeError, ValueError):
                    try:
                        save_update_handoff(
                            self._data_directory,
                            self._version,
                            update.version,
                            launch_failed=True,
                        )
                    except OSError:
                        # Первая отметка всё равно защищает от повторного запуска.
                        pass
                    self._handoff_note = LAUNCH_ERROR
                    self._mark_update_failed(LAUNCH_ERROR)
                    return
                self.parent.close()
        except Timeout:
            self._update_message(
                "Обновление готово. Дождёмся окончания обмена с весами."
            )
        except OSError:
            self._mark_update_failed(
                "Не удалось получить блокировку для установки обновления."
            )

    def _install_wait_reason(self, *, protect_retry: bool = True) -> str:
        try:
            rules = AutomationStore(self._data_directory).read().rules
            if any(rule.phase in ("test", "on") for rule in rules.values()):
                return "Отключите расписания автовыгрузки перед обновлением программы."
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return "Проверьте состояние автовыгрузки перед обновлением."
        return self.conditions().wait_reason(
            automatic=not self._manual_install and self._auto_install_enabled(),
            protect_retry=protect_retry,
            confirmed_retry=self._confirmed_retry_loss
            if self._manual_install
            else None,
        )

    def _mark_update_failed(self, message: str) -> None:
        if self._update is not None:
            self._failed_update = self._update.version
        self._downloaded_installer = None
        self._manual_install = False
        self._update_message(message)

    def open_update_release(self) -> None:
        url = self._update.url if self._update is not None else LATEST_RELEASE_URL
        if not QDesktopServices.openUrl(QUrl(url)):
            self.settings.set_update_status("Не удалось открыть браузер.")
            self.update_message.setText("Не удалось открыть браузер.")

    def shutdown(self) -> None:
        self._updates_closed = True
        self._update_timer.stop()
        self._background_update_timer.stop()
        self._install_timer.stop()
        self._update_executor.shutdown(wait=False)
