"""Проверка подписи и формата манифеста обновления."""

import json
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

from .key import PUBLIC_KEY
from .releases import VERSION, UpdateCheckError

MAX_SIGNATURE_BYTES = 64
MAX_PACKAGE_BYTES = 150 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")


def verify_manifest_signature(manifest: bytes, signature: bytes) -> None:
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


def parse_manifest(manifest: bytes, expected_version: str) -> tuple[str, int]:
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
