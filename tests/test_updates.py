import asyncio
import json
import socket
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from shtrih_print_sync import updates
from shtrih_print_sync.updates import (
    Update,
    UpdateCheckError,
    check_for_update,
    update_from_release,
)

SETUP_NAME = "ShtrihPrintSync-Setup.exe"
REPOSITORY = "https://github.com/thegrayfoxxx/shtrih-print-sync"


def _canonical_url(tag: str) -> str:
    return f"{REPOSITORY}/releases/tag/{tag}"


def _asset(
    *,
    name: object = SETUP_NAME,
    state: object = "uploaded",
    size: object = 1024,
) -> dict[str, object]:
    return {"name": name, "state": state, "size": size}


def _release(
    tag: object = "v1.2.3",
    *,
    assets: list[object] | None = None,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "assets": [_asset()] if assets is None else assets,
    }
    payload.update(extra)
    return payload


@contextmanager
def _serve(status: int, body: bytes) -> Generator[tuple[str, list[tuple[str, str]]]]:
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requests.append((self.command, self.path))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/releases/latest", requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize(
    ("current_version", "tag"),
    [
        ("1.2.2", "v1.2.3"),
        ("1.9.0", "v1.10.0"),
        ("0.1.0", "v1.0.0"),
    ],
)
def test_newer_stable_release_returns_canonical_update(
    current_version: str, tag: str
) -> None:
    update = update_from_release(_release(tag), current_version)

    assert update == Update(tag.removeprefix("v"), _canonical_url(tag))


def test_remote_urls_are_never_trusted() -> None:
    payload = _release(
        "v1.2.3",
        html_url="https://evil.example/releases/tag/v9.9.9",
        url="https://evil.example/api/releases/1",
        tarball_url="https://evil.example/archive.tar.gz",
        zipball_url="https://evil.example/archive.zip",
    )
    payload["assets"] = [
        {
            **_asset(),
            "url": "https://evil.example/api/assets/1",
            "browser_download_url": "https://evil.example/download/setup.exe",
        }
    ]

    assert update_from_release(payload, "1.0.0") == Update(
        "1.2.3", _canonical_url("v1.2.3")
    )


@pytest.mark.parametrize(
    ("current_version", "tag"),
    [
        ("1.2.3", "v1.2.3"),
        ("1.10.0", "v1.9.9"),
    ],
)
def test_same_or_older_release_returns_none(current_version: str, tag: str) -> None:
    assert update_from_release(_release(tag), current_version) is None


@pytest.mark.parametrize(
    "current_version",
    [
        "",
        "v1.2.3",
        "1.2.3-beta",
    ],
)
def test_invalid_current_version_raises_value_error(current_version: str) -> None:
    with pytest.raises(ValueError):
        update_from_release(_release("v9.9.9"), current_version)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="none"),
        pytest.param({}, id="empty-mapping"),
        pytest.param({"tag_name": 123}, id="tag-number"),
        pytest.param({"tag_name": "v1.2.3"}, id="missing-assets"),
        pytest.param({"tag_name": "v1.2.3", "assets": {}}, id="assets-mapping"),
        pytest.param({"tag_name": "v1.2.3", "assets": ["setup"]}, id="asset-string"),
    ],
)
def test_invalid_release_payload_returns_none(payload: object) -> None:
    assert update_from_release(payload, "1.0.0") is None


@pytest.mark.parametrize(
    "tag",
    [
        "1.2.3",
        "V1.2.3",
        "v1.2.3-rc.1",
        "v1.2.3+build",
        "v1.02.3",
    ],
)
def test_non_stable_or_inexact_tag_returns_none(tag: str) -> None:
    assert update_from_release(_release(tag), "1.0.0") is None


@pytest.mark.parametrize(
    "flags",
    [
        pytest.param({"draft": True}, id="draft"),
        pytest.param({"prerelease": True}, id="prerelease"),
    ],
)
def test_draft_and_prerelease_are_rejected(flags: dict[str, bool]) -> None:
    payload = _release("v9.9.9")
    payload.update(flags)
    assert update_from_release(payload, "1.0.0") is None


def test_exact_uploaded_installer_among_other_assets_is_accepted() -> None:
    payload = _release(
        "v1.2.3",
        assets=[
            _asset(name="ShtrihPrintSync-Setup.exe.sig", size=64),
            _asset(name="README.txt", size=10),
            _asset(size=1),
        ],
    )

    assert update_from_release(payload, "1.2.2") == Update(
        "1.2.3", _canonical_url("v1.2.3")
    )


@pytest.mark.parametrize(
    "assets",
    [
        pytest.param([], id="missing"),
        pytest.param(
            [_asset(name="ShtrihPrintSync-Setup.exe.sig")], id="signature-only"
        ),
        pytest.param([_asset(state="new")], id="state-new"),
        pytest.param([_asset(size=0)], id="size-zero"),
        pytest.param([_asset(size=True)], id="size-boolean"),
    ],
)
def test_release_without_a_valid_installer_returns_none(
    assets: list[object],
) -> None:
    payload = _release("v1.2.3", assets=assets)
    assert update_from_release(payload, "1.2.2") is None


def test_check_for_update_returns_newer_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _release(
        "v1.10.0",
        html_url="https://evil.example/releases/tag/v99.0.0",
    )
    with _serve(200, json.dumps(payload).encode()) as (url, requests):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        update = asyncio.run(check_for_update("1.9.0"))

    assert update == Update("1.10.0", _canonical_url("v1.10.0"))
    assert requests == [("GET", "/releases/latest")]


def test_check_for_update_returns_none_on_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _serve(404, b"not found") as (url, _):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        assert asyncio.run(check_for_update("1.0.0")) is None


@pytest.mark.parametrize(
    ("status", "body", "secret"),
    [
        pytest.param(200, b"{not json", "{not json", id="bad-json"),
        pytest.param(
            500,
            b'{"message":"internal secret details"}',
            "internal secret details",
            id="http-500",
        ),
    ],
)
def test_check_for_update_raises_safe_error_for_bad_response(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    secret: str,
) -> None:
    with _serve(status, body) as (url, _):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        with pytest.raises(UpdateCheckError) as error:
            asyncio.run(check_for_update("1.0.0"))

    message = str(error.value)
    assert message
    assert secret not in message
    assert "127.0.0.1" not in message


def test_check_for_update_raises_safe_error_on_network_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    monkeypatch.setattr(
        updates,
        "LATEST_RELEASE_URL",
        f"http://127.0.0.1:{port}/releases/latest",
    )
    with pytest.raises(UpdateCheckError) as error:
        asyncio.run(check_for_update("1.0.0"))

    message = str(error.value)
    assert message
    assert "127.0.0.1" not in message
