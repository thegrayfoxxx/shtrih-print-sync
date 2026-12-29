"""Только для одноразовой учётной записи в тесте службы Windows."""

import sys
from pathlib import Path

from shtrih_print_sync.infrastructure.storage.local import LocalSettings

if sys.platform == "win32":
    import win32api
    import win32con
    import win32security


def seed() -> None:
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
    )
    sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    directory = Path(sys.argv[2]).parent
    if (
        win32security.ConvertSidToStringSid(sid) != sys.argv[1]
        or not directory.parents[2].name.startswith("scale")
        or not (directory / "automation.sqlite3").is_file()
        or (directory / "settings.json").exists()
    ):
        raise RuntimeError("Expected disposable cashier profile")
    storage = LocalSettings(directory)
    for key, value in {
        "SHOP_ODATA_USER": "shop-user",
        "SHOP_ODATA_PASSWORD": "shop-password",
        "COUNTER_PASSWORD": "30",
    }.items():
        storage.credentials.set_secret(key, value)
        assert storage.get_secret(key) == value


if __name__ == "__main__" and sys.platform == "win32":
    seed()
