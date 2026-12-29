"""Проверка опубликованных стабильных сборок для Windows."""

import json
import re
import ssl
import sys
from asyncio import IncompleteReadError
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import truststore
from aiohttp import (
    ClientConnectorCertificateError,
    ClientConnectorSSLError,
    ClientError,
    ClientSession,
    ClientSSLError,
    ClientTimeout,
    TCPConnector,
)

from ..storage.files import write_json

REPOSITORY = "thegrayfoxxx/shtrih-print-sync"
RELEASES_PATH = f"/{REPOSITORY}/releases"
GITHUB_ORIGIN = "https://github.com"
GITHUB_API_ORIGIN = "https://api.github.com"
RELEASE_NOTES_PATH = f"/repos/{REPOSITORY}/releases/tags/v"
LATEST_RELEASE_URL = f"{GITHUB_ORIGIN}{RELEASES_PATH}/latest"
INSTALLER_NAME = "ShtrihPrintSync-Setup.exe"
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
REDIRECT_STATUS = (301, 302, 303, 307, 308)
CHECK_TIMEOUT = 12
MAX_RELEASE_NOTES_BYTES = 128 * 1024
CHECK_CACHE = "update-check.json"


class UpdateCheckError(Exception):
    """Безопасное для показа сообщение об ошибке обновления."""

    def __init__(self, message: str, *, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


@dataclass(frozen=True)
class Update:
    version: str
    url: str


@dataclass(frozen=True)
class ReleaseCheck:
    latest_version: str
    http_status: int

    def update_for(self, current_version: str) -> Update | None:
        if version_parts(self.latest_version) <= version_parts(current_version):
            return None
        return Update(
            self.latest_version,
            f"{GITHUB_ORIGIN}{RELEASES_PATH}/tag/v{self.latest_version}",
        )


@dataclass(frozen=True)
class CachedReleaseCheck:
    checked_at: int
    release: ReleaseCheck


def installed_version() -> str | None:
    try:
        return version("shtrih-print-sync")
    except PackageNotFoundError:
        return None


def version_parts(value: str) -> tuple[int, int, int]:
    match = VERSION.fullmatch(value)
    if match is None:
        raise ValueError("Не удалось определить номер текущей версии.")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def _release_version(location: str) -> str | None:
    # Exact prefixes also reject other hosts, repositories, credentials and ports.
    prefix = f"{RELEASES_PATH}/tag/v"
    path = location.removeprefix(GITHUB_ORIGIN)
    if path.startswith(prefix) and VERSION.fullmatch(value := path[len(prefix) :]):
        return value
    return None


def update_connector() -> TCPConnector:
    if sys.platform == "win32":
        # Use the Windows trust policy and chain builder for GitHub connections.
        return TCPConnector(ssl=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    return TCPConnector()


def describe_update_tls_error(error: ClientSSLError) -> str:
    if isinstance(error, ClientConnectorCertificateError):
        message = "Не удалось проверить сертификат GitHub."
        code = getattr(error.certificate_error, "verify_code", None)
        if type(code) is int:
            return f"{message} Код проверки: 0x{code & 0xFFFFFFFF:08X}."
        return message
    message = "Не удалось установить защищённое соединение с GitHub."
    if isinstance(error, ClientConnectorSSLError):
        reason = getattr(error.os_error, "reason", None)
        if isinstance(reason, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", reason):
            return f"{message} TLS: {reason}."
    return message


async def check_for_update(current_version: str) -> ReleaseCheck:
    version_parts(current_version)
    try:
        async with (
            ClientSession(
                timeout=ClientTimeout(total=CHECK_TIMEOUT),
                connector=update_connector(),
            ) as session,
            session.get(LATEST_RELEASE_URL, allow_redirects=False) as response,
        ):
            status = response.status
            if status >= 400:
                raise UpdateCheckError(
                    f"GitHub ответил ошибкой HTTP {status}.", http_status=status
                )
            locations = response.headers.getall("Location", [])
            if status in REDIRECT_STATUS and len(locations) == 1:
                if latest := _release_version(locations[0]):
                    return ReleaseCheck(latest, status)
            raise UpdateCheckError(
                f"GitHub вернул неожиданный ответ (HTTP {status}).",
                http_status=status,
            )
    except TimeoutError:
        raise UpdateCheckError("GitHub не ответил вовремя.") from None
    except ClientSSLError as error:
        raise UpdateCheckError(describe_update_tls_error(error)) from None
    except ClientError:
        raise UpdateCheckError("Не удалось подключиться к GitHub.") from None


def _release_notes_text(payload: bytes, version: str, status: int) -> str:
    unexpected = "GitHub вернул неожиданный ответ."
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        raise UpdateCheckError(unexpected, http_status=status) from None
    if not isinstance(data, dict):
        raise UpdateCheckError(unexpected, http_status=status)
    if data.get("tag_name") != f"v{version}":
        raise UpdateCheckError(
            "GitHub вернул описание другой версии обновления.", http_status=status
        )
    if data.get("draft") is not False or data.get("prerelease") is not False:
        raise UpdateCheckError(
            "GitHub вернул описание нестабильного обновления.", http_status=status
        )
    body = data.get("body")
    if body is None:
        return ""
    if not isinstance(body, str):
        raise UpdateCheckError(unexpected, http_status=status)
    return body


async def read_release_notes(update: Update) -> str:
    """Читает описание только стабильной версии из официального GitHub API."""
    version_parts(update.version)
    url = f"{GITHUB_API_ORIGIN}{RELEASE_NOTES_PATH}{update.version}"
    try:
        async with (
            ClientSession(
                timeout=ClientTimeout(total=CHECK_TIMEOUT),
                connector=update_connector(),
            ) as session,
            session.get(url, allow_redirects=False) as response,
        ):
            status = response.status
            if status >= 400:
                raise UpdateCheckError(
                    f"GitHub ответил ошибкой HTTP {status}.", http_status=status
                )
            if status != 200:
                raise UpdateCheckError(
                    f"GitHub вернул неожиданный ответ (HTTP {status}).",
                    http_status=status,
                )
            length = response.content_length
            too_long = "GitHub вернул слишком длинное описание обновления."
            if length is not None and length > MAX_RELEASE_NOTES_BYTES:
                raise UpdateCheckError(too_long, http_status=status)
            try:
                await response.content.readexactly(MAX_RELEASE_NOTES_BYTES + 1)
            except IncompleteReadError as eof:
                return _release_notes_text(eof.partial, update.version, status)
            raise UpdateCheckError(too_long, http_status=status)
    except TimeoutError:
        raise UpdateCheckError("GitHub не ответил вовремя.") from None
    except ClientSSLError as error:
        raise UpdateCheckError(describe_update_tls_error(error)) from None
    except ClientError:
        raise UpdateCheckError("Не удалось подключиться к GitHub.") from None


def load_cached_check(directory: Path) -> CachedReleaseCheck | None:
    try:
        data = json.loads((directory / CHECK_CACHE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    checked_at = data.get("checked_at")
    latest_version = data.get("latest_version")
    status = data.get("http_status")
    if (
        type(checked_at) is int
        and checked_at > 0
        and isinstance(latest_version, str)
        and VERSION.fullmatch(latest_version)
        and type(status) is int
        and status in REDIRECT_STATUS
    ):
        return CachedReleaseCheck(checked_at, ReleaseCheck(latest_version, status))
    return None


def save_cached_check(directory: Path, check: CachedReleaseCheck) -> None:
    write_json(
        directory / CHECK_CACHE,
        {
            "checked_at": check.checked_at,
            "latest_version": check.release.latest_version,
            "http_status": check.release.http_status,
        },
    )
