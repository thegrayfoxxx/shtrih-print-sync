"""Загрузка и проверка подписанного установщика обновления."""

import hashlib
import json
import os
import re
import tempfile
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit

from aiohttp import (
    ClientError,
    ClientResponse,
    ClientSession,
    ClientSSLError,
    ClientTimeout,
)
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

from .update_key import PUBLIC_KEY
from .updates import (
    INSTALLER_NAME,
    REPOSITORY,
    VERSION,
    Update,
    UpdateCheckError,
    describe_update_tls_error,
    update_connector,
)

RELEASE_DOWNLOAD_URL = f"https://github.com/{REPOSITORY}/releases/download"
MANIFEST_NAME = "update-manifest.json"
SIGNATURE_NAME = "update-manifest.sig"

GITHUB_HOST = "github.com"
RELEASE_ASSET_HOSTS = frozenset(
    {
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
RELEASE_PATH_PREFIX = f"/{REPOSITORY}/releases/download/v"

MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 64
MAX_PACKAGE_BYTES = 150 * 1024 * 1024
MAX_REDIRECTS = 4

SHA256 = re.compile(r"[0-9a-f]{64}")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_PROGRESS_INTERVAL = 0.1

_SAFE_DOWNLOAD_ERROR = "Не удалось скачать обновление с GitHub."


@dataclass(frozen=True, slots=True)
class UpdateProgress:
    """Этап загрузки обновления для отображения в интерфейсе.

    ``received`` и ``total`` заполняются только при потоковой загрузке
    установщика. ``total`` — размер из подписанного манифеста.
    """

    message: str
    received: int | None = None
    total: int | None = None


def _report_progress(
    on_progress: Callable[[UpdateProgress], None] | None,
    message: str,
    *,
    received: int | None = None,
    total: int | None = None,
) -> None:
    if on_progress is not None:
        on_progress(UpdateProgress(message, received, total))


@asynccontextmanager
async def _open(session: ClientSession, url: str) -> AsyncGenerator[ClientResponse]:
    current = url
    _validate_initial_url(current)
    for _ in range(MAX_REDIRECTS + 1):
        async with session.get(current, allow_redirects=False) as response:
            if response.status in REDIRECT_STATUSES:
                location = response.headers.get("Location")
                if not location:
                    raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR)
                current = urljoin(current, location)
                _validate_redirect_url(current)
                continue
            if response.status != 200:
                raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR)
            yield response
            return
    raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR)


def _split_https_url(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR) from None
    if (
        parsed.scheme != "https"
        or host is None
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR)
    return host, parsed.path


def _validate_initial_url(url: str) -> None:
    """Разрешает только канонический HTTPS-адрес выпуска на GitHub."""
    host, path = _split_https_url(url)
    if host != GITHUB_HOST or not path.startswith(RELEASE_PATH_PREFIX):
        raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR)


def _validate_redirect_url(url: str) -> None:
    """Разрешает только HTTPS-домены файлов выпусков GitHub."""
    host, _ = _split_https_url(url)
    if host not in RELEASE_ASSET_HOSTS:
        raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR)


async def _read_limited(
    response: ClientResponse, limit: int, *, too_large: str
) -> bytes:
    if response.content_length is not None and response.content_length > limit:
        raise UpdateCheckError(too_large)
    body = bytearray()
    async for chunk in response.content.iter_chunked(16 * 1024):
        body.extend(chunk)
        if len(body) > limit:
            raise UpdateCheckError(too_large)
    return bytes(body)


async def _download_bytes(
    session: ClientSession, url: str, limit: int, *, too_large: str
) -> bytes:
    async with _open(session, url) as response:
        return await _read_limited(response, limit, too_large=too_large)


def _verify_manifest_signature(manifest: bytes, signature: bytes) -> None:
    if len(signature) != MAX_SIGNATURE_BYTES:
        raise UpdateCheckError("Подпись обновления повреждена.")
    if not isinstance(PUBLIC_KEY, bytes) or len(PUBLIC_KEY) != 32:
        raise UpdateCheckError("Не удалось проверить подпись обновления.")
    try:
        key = ed25519.Ed25519PublicKey.from_public_bytes(PUBLIC_KEY)
        key.verify(signature, manifest)
    except (InvalidSignature, ValueError):
        raise UpdateCheckError("Подпись обновления недействительна.") from None


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(_: str) -> object:
    raise ValueError


def _parse_manifest(manifest: bytes, expected_version: str) -> tuple[str, int]:
    try:
        payload = json.loads(
            manifest.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError):
        raise UpdateCheckError("GitHub вернул неверный манифест обновления.") from None
    if not isinstance(payload, dict) or set(payload) != {"version", "sha256", "size"}:
        raise UpdateCheckError("GitHub вернул неверный манифест обновления.")
    version = payload["version"]
    digest = payload["sha256"]
    size = payload["size"]
    if (
        not isinstance(version, str)
        or VERSION.fullmatch(version) is None
        or not isinstance(digest, str)
        or SHA256.fullmatch(digest) is None
        or type(size) is not int
        or size <= 0
        or size > MAX_PACKAGE_BYTES
    ):
        raise UpdateCheckError("GitHub вернул неверный манифест обновления.")
    if version != expected_version:
        raise UpdateCheckError("Версия в манифесте не совпадает с обновлением.")
    return digest, size


def _package_path(data_directory: Path, version: str) -> Path:
    return Path(data_directory) / "updates" / f"ShtrihPrintSync-Setup-{version}.exe"


def _release_asset_url(version: str, name: str) -> str:
    return f"{RELEASE_DOWNLOAD_URL}/v{version}/{name}"


async def _download_package(
    session: ClientSession,
    url: str,
    destination: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    on_progress: Callable[[UpdateProgress], None] | None = None,
) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".part",
        dir=destination.parent,
    )
    temporary = Path(temporary_name)
    digest = hashlib.sha256()
    received = 0
    try:
        _report_progress(
            on_progress,
            "Скачиваем установщик обновления…",
            received=received,
            total=expected_size,
        )
        last_progress_at = monotonic()
        async with _open(session, url) as response:
            if (
                response.content_length is not None
                and response.content_length > expected_size
            ):
                raise UpdateCheckError(
                    "Установщик обновления больше заявленного размера."
                )
            with os.fdopen(descriptor, "wb") as file:
                descriptor = -1
                async for chunk in response.content.iter_chunked(64 * 1024):
                    received += len(chunk)
                    if received > expected_size:
                        raise UpdateCheckError(
                            "Установщик обновления больше заявленного размера."
                        )
                    file.write(chunk)
                    digest.update(chunk)
                    now = monotonic()
                    if (
                        received == expected_size
                        or now - last_progress_at >= _PROGRESS_INTERVAL
                    ):
                        last_progress_at = now
                        _report_progress(
                            on_progress,
                            "Скачиваем установщик обновления…",
                            received=received,
                            total=expected_size,
                        )
                if received != expected_size:
                    raise UpdateCheckError(
                        "Установщик обновления загружен не полностью."
                    )
                file.flush()
                os.fsync(file.fileno())
        _report_progress(on_progress, "Проверяем целостность установщика…")
        if digest.hexdigest() != expected_sha256:
            raise UpdateCheckError("Контрольная сумма установщика не совпадает.")
        os.replace(temporary, destination)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


async def download_update(
    update: Update,
    data_directory: Path,
    *,
    on_progress: Callable[[UpdateProgress], None] | None = None,
) -> Path:
    """Скачивает проверенный установщик стабильного выпуска.

    Возвращает путь к одному кэшированному файлу для версии в
    ``data_directory/updates``. Подпись манифеста, версия, размер и SHA-256
    проверяются до атомарной замены целевого файла.

    Необязательный ``on_progress`` вызывается с ``UpdateProgress`` на каждом
    этапе. При потоковой загрузке установщика ``received``/``total`` берутся
    из подписанного размера; уведомления ограничены по частоте.
    """
    if not isinstance(update, Update) or VERSION.fullmatch(update.version) is None:
        raise UpdateCheckError("Некорректные данные обновления.")
    version = update.version
    destination = _package_path(data_directory, version)
    try:
        if destination.is_file() and destination.stat().st_size > 0:
            _report_progress(on_progress, "Используем уже скачанный установщик.")
            return destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        manifest_url = _release_asset_url(version, MANIFEST_NAME)
        signature_url = _release_asset_url(version, SIGNATURE_NAME)
        package_url = _release_asset_url(version, INSTALLER_NAME)
        timeout = ClientTimeout(total=None, connect=15, sock_read=60)
        async with ClientSession(
            timeout=timeout,
            auto_decompress=False,
            trust_env=False,
            connector=update_connector(),
        ) as session:
            _report_progress(on_progress, "Скачиваем манифест обновления…")
            manifest = await _download_bytes(
                session,
                manifest_url,
                MAX_MANIFEST_BYTES,
                too_large="Манифест обновления слишком большой.",
            )
            _report_progress(on_progress, "Скачиваем подпись обновления…")
            signature = await _download_bytes(
                session,
                signature_url,
                MAX_SIGNATURE_BYTES,
                too_large="Подпись обновления повреждена.",
            )
            _report_progress(on_progress, "Проверяем подпись обновления…")
            _verify_manifest_signature(manifest, signature)
            expected_sha256, expected_size = _parse_manifest(manifest, version)
            await _download_package(
                session,
                package_url,
                destination,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                on_progress=on_progress,
            )
    except UpdateCheckError:
        raise
    except ClientSSLError as error:
        raise UpdateCheckError(describe_update_tls_error(error)) from None
    except (ClientError, TimeoutError, OSError, ValueError):
        raise UpdateCheckError(_SAFE_DOWNLOAD_ERROR) from None
    return destination
