#!/usr/bin/env python3
"""Create and sign the self-update manifest for a Windows release.

Produces, next to ``ShtrihPrintSync-Setup.exe``:

* ``update-manifest.json`` -- exactly
  ``{"version":"X.Y.Z","sha256":"<64 lowercase hex>","size":<positive int>}``
  (compact UTF-8, no trailing newline);
* ``update-manifest.sig`` -- the raw 64-byte Ed25519 signature of those exact
  manifest bytes.

The private seed is read from the ``UPDATE_SIGNING_KEY`` environment variable
as standard Base64 of the raw 32-byte Ed25519 seed.  The derived public key
must match ``shtrih_print_sync.infrastructure.updates.key.PUBLIC_KEY``; otherwise nothing is
written and the process fails.  The secret is never printed or stored.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import sys
from pathlib import Path
from typing import Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from shtrih_print_sync.infrastructure.updates.key import PUBLIC_KEY

INSTALLER_NAME: Final = "ShtrihPrintSync-Setup.exe"
MANIFEST_NAME: Final = "update-manifest.json"
SIGNATURE_NAME: Final = "update-manifest.sig"
SECRET_NAME: Final = "UPDATE_SIGNING_KEY"

VERSION_PATTERN: Final = re.compile(
    r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"
)
SHA256_PATTERN: Final = re.compile(r"[0-9a-f]{64}")
SEED_BASE64_PATTERN: Final = re.compile(r"[A-Za-z0-9+/]{43}=")
HEX_KEY_PATTERN: Final = re.compile(r"[0-9a-fA-F]{64}")

CHUNK_SIZE: Final = 1024 * 1024
SIGNATURE_SIZE: Final = 64
SEED_SIZE: Final = 32
PUBLIC_KEY_SIZE: Final = 32


class SigningError(Exception):
    """The release manifest could not be signed safely."""


def _expected_public_key() -> bytes:
    """Return the raw 32-byte public key derived from ``update_key``."""
    value: object = PUBLIC_KEY
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
    elif isinstance(value, str):
        candidate = value.strip()
        if HEX_KEY_PATTERN.fullmatch(candidate):
            raw = bytes.fromhex(candidate)
        else:
            try:
                raw = base64.b64decode(candidate, validate=True)
            except (binascii.Error, ValueError):
                raw = b""
    else:
        raw = b""
    if len(raw) != PUBLIC_KEY_SIZE:
        raise SigningError(
            "shtrih_print_sync.infrastructure.updates.key.PUBLIC_KEY must be the raw 32-byte "
            "Ed25519 public key."
        )
    return raw


def _decode_seed(encoded: str) -> bytes:
    """Decode the update signing secret without ever echoing it."""
    candidate = encoded.strip()
    if SEED_BASE64_PATTERN.fullmatch(candidate) is None:
        raise SigningError(
            f"{SECRET_NAME} must be standard Base64 of a raw 32-byte Ed25519 seed."
        )
    try:
        seed = base64.b64decode(candidate, validate=True)
    except (binascii.Error, ValueError) as error:
        raise SigningError(f"{SECRET_NAME} is not valid Base64.") from error
    if len(seed) != SEED_SIZE:
        raise SigningError(f"{SECRET_NAME} must decode to exactly 32 bytes.")
    return seed


def _hash_installer(path: Path) -> tuple[str, int]:
    """Stream the installer and return its lowercase SHA-256 and size."""
    if not path.is_file():
        raise SigningError(f"Installer not found: {path}")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    if size <= 0:
        raise SigningError("Installer is empty.")
    return digest.hexdigest(), size


def _manifest_bytes(version: str, sha256: str, size: int) -> bytes:
    if VERSION_PATTERN.fullmatch(version) is None:
        raise SigningError(
            f"Version must be stable X.Y.Z without leading zeros: {version!r}"
        )
    if SHA256_PATTERN.fullmatch(sha256) is None:
        raise SigningError("Computed SHA-256 is not 64 lowercase hex digits.")
    if type(size) is not int or size <= 0:
        raise SigningError("Installer size must be a positive integer.")
    payload = {"version": version, "sha256": sha256, "size": size}
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )
    if json.loads(encoded) != payload:
        raise SigningError("Internal error: manifest does not round-trip.")
    return encoded


def _load_private_key() -> ed25519.Ed25519PrivateKey:
    encoded = os.environ.get(SECRET_NAME)
    if not encoded:
        raise SigningError(f"{SECRET_NAME} is not set or is empty.")
    seed = _decode_seed(encoded)
    try:
        private_key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    except ValueError as error:
        raise SigningError(f"{SECRET_NAME} could not be loaded.") from error
    derived = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    expected = _expected_public_key()
    if not hmac.compare_digest(derived, expected):
        raise SigningError(
            "The key in "
            f"{SECRET_NAME} does not match "
            "shtrih_print_sync.infrastructure.updates.key.PUBLIC_KEY."
        )
    return private_key


def sign_installer(version: str, installer: Path) -> tuple[Path, Path]:
    """Write the manifest and signature next to ``installer``."""
    if installer.name != INSTALLER_NAME:
        raise SigningError(
            f"Expected the stable installer name {INSTALLER_NAME!r}, "
            f"got {installer.name!r}."
        )
    sha256, size = _hash_installer(installer)
    manifest = _manifest_bytes(version, sha256, size)

    private_key = _load_private_key()
    signature = private_key.sign(manifest)
    if len(signature) != SIGNATURE_SIZE:
        raise SigningError("Ed25519 produced an unexpected signature size.")
    try:
        ed25519.Ed25519PublicKey.from_public_bytes(_expected_public_key()).verify(
            signature, manifest
        )
    except InvalidSignature as error:
        raise SigningError("The produced signature did not verify.") from error

    output_dir = installer.parent
    manifest_path = output_dir / MANIFEST_NAME
    signature_path = output_dir / SIGNATURE_NAME
    manifest_path.write_bytes(manifest)
    signature_path.write_bytes(signature)
    print(
        f"Signed {version}: {sha256} ({size} bytes) -> "
        f"{manifest_path}, {signature_path}"
    )
    return manifest_path, signature_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create update-manifest.json and update-manifest.sig."
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Stable release version in X.Y.Z form.",
    )
    parser.add_argument(
        "--exe",
        required=True,
        type=Path,
        help=f"Path to the built {INSTALLER_NAME} installer.",
    )
    args = parser.parse_args(argv)
    try:
        sign_installer(args.version, args.exe)
    except SigningError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
