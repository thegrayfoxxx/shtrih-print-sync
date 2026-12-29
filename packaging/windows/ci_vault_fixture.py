"""Только для одноразовой учётной записи в тесте службы Windows."""

import sys

from shtrih_print_sync.infrastructure.storage.files import data_dir
from shtrih_print_sync.infrastructure.storage.local import LocalSettings


def seed() -> None:
    directory = data_dir()
    if (
        len(sys.argv) != 2
        or directory.parents[2].name != sys.argv[1]
        or not sys.argv[1].startswith("scale")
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


if __name__ == "__main__":
    seed()
