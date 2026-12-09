"""Проверка опубликованных стабильных сборок для Windows."""

import json
import re
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version

from aiohttp import ClientError, ClientSession, ClientTimeout

REPOSITORY = "thegrayfoxxx/shtrih-print-sync"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
INSTALLER_NAME = "ShtrihPrintSync-Setup.exe"
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
MAX_RELEASE_BYTES = 1024 * 1024


class UpdateCheckError(Exception):
    """Не удалось прочитать список обновлений."""


@dataclass(frozen=True)
class Update:
    version: str
    url: str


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


def update_from_release(payload: object, current_version: str) -> Update | None:
    current = version_parts(current_version)
    if (
        not isinstance(payload, dict)
        or payload.get("draft")
        or payload.get("prerelease")
    ):
        return None
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v"):
        return None
    release_version = tag[1:]
    if VERSION.fullmatch(release_version) is None:
        return None
    if version_parts(release_version) <= current:
        return None
    assets = payload.get("assets")
    if not isinstance(assets, list) or not any(
        isinstance(asset, dict)
        and asset.get("name") == INSTALLER_NAME
        and asset.get("state") == "uploaded"
        and type(size := asset.get("size")) is int
        and size > 0
        for asset in assets
    ):
        return None
    return Update(
        release_version, f"https://github.com/{REPOSITORY}/releases/tag/{tag}"
    )


async def check_for_update(current_version: str) -> Update | None:
    version_parts(current_version)
    try:
        async with (
            ClientSession(timeout=ClientTimeout(total=4)) as session,
            session.get(
                LATEST_RELEASE_URL,
                headers={"Accept": "application/vnd.github+json"},
                allow_redirects=False,
            ) as response,
        ):
            if response.status == 404:
                return None
            if response.status != 200:
                raise UpdateCheckError("Не удалось проверить обновления на GitHub.")
            body = bytearray()
            async for chunk in response.content.iter_chunked(16 * 1024):
                body.extend(chunk)
                if len(body) > MAX_RELEASE_BYTES:
                    raise UpdateCheckError("GitHub вернул слишком большой ответ.")
            payload = json.loads(body)
    except (ClientError, TimeoutError, ValueError):
        raise UpdateCheckError("Не удалось проверить обновления на GitHub.") from None
    if not isinstance(payload, dict):
        raise UpdateCheckError("GitHub вернул неверные данные о выпуске.")
    return update_from_release(payload, current_version)
