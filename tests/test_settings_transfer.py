import json
from pathlib import Path
from typing import Any, cast

import pytest

from shtrih_print_sync.config import parse_settings
from shtrih_print_sync.settings_transfer import (
    DEFAULT_SOURCE_ID,
    EXPORT_VERSION,
    LEGACY_EXPORT_VERSION,
    SCALE_PASSWORD_REF,
    SOURCE_PASSWORD_REF,
    SOURCE_USERNAME_REF,
    export_settings,
    read_settings_export,
)

PRODUCT_1 = "00000000-0000-0000-0000-000000000001"
PRODUCT_2 = "00000000-0000-0000-0000-000000000002"


def settings_data() -> dict[str, Any]:
    return {
        "sources": {
            "shop": {
                "title": "Магазин",
                "url": "https://example.com/shop",
                "timezone": "Europe/Moscow",
                "username_env": "real_user_ref",
                "password_env": "real_source_password_ref",
                "token": "must-not-be-exported",
            },
            "warehouse": {
                "title": "Склад",
                "url": "https://example.com/warehouse",
                "username_env": "real_warehouse_user_ref",
                "password_env": "real_warehouse_password_ref",
                "secret": "must-not-be-exported",
            },
        },
        "profiles": {
            "retail": {
                "source": "shop",
                "entity": "Catalog_Goods",
                "filter": "IsWeighted eq true",
                "plu": "PLU",
                "code": "Code",
                "name": "Description",
                "price": "Price",
                "upload_zero_price": True,
                "long_names": "shorten",
                "title": "Фрукты",
                "selected_products": [PRODUCT_1, PRODUCT_2],
                "comment": "unknown profile field",
            },
            "priced": {
                "source": "warehouse",
                "entity": "Catalog_Goods",
                "filter": "IsWeighted eq true",
                "plu": "PLU",
                "code": "Code",
                "name": "Description",
                "product_key": "Ref_Key",
                "missing_price": "skip",
                "prices": {
                    "entity": "InformationRegister_Prices",
                    "product_key": "Nomenclature_Key",
                    "value": "Price",
                    "filter": "PriceType eq 'Retail'",
                    "period": "Period",
                    "missing_kg_price": "skip",
                    "wrong_unit_price": "stop",
                    "comment": "unknown prices field",
                },
            },
        },
        "scales": {
            "counter": {
                "name": "Прилавок",
                "host": "127.0.0.1",
                "port": 1111,
                "local_port": 0,
                "timeout": 1.5,
                "transport": "udp",
                "password_env": "real_scale_password_ref",
                "profile": "retail",
                "enabled": True,
                "batch_upload": True,
                "fast_load": True,
                "lookup_new_plu_only": True,
                "upload_descriptions": True,
                "verify_item_code": False,
                "verify_plu": False,
                "verify_messages": False,
                "udp_read_retries": 2,
                "token": "must-not-be-exported",
            },
            "archive": {
                "name": "Архив",
                "host": "127.0.0.2",
                "port": 1112,
                "password_env": "real_archive_password_ref",
                "profile": "retail",
                "enabled": False,
                "comment": "unknown scale field",
            },
        },
        "scale_groups": {
            "floor": {
                "name": "Торговый зал",
                "members": ["counter", "archive"],
                "secret": "must-not-be-exported",
            }
        },
        "admin": {"salt": "deadbeef", "hash": "must-not-be-exported"},
    }


def legacy_settings_data() -> dict[str, Any]:
    data = settings_data()
    sources = data.pop("sources")
    source = dict(sources["shop"])
    data["source"] = source
    for profile in data["profiles"].values():
        profile.pop("source")
    return data


def test_export_is_v2_canonical_and_sanitized(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    export_settings(settings_data(), path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == EXPORT_VERSION
    assert EXPORT_VERSION == 2
    assert set(raw) == {"version", "sources", "profiles", "scales", "scale_groups"}
    assert "source" not in raw
    assert raw["sources"] == {
        "shop": {
            "title": "Магазин",
            "url": "https://example.com/shop",
            "timezone": "Europe/Moscow",
        },
        "warehouse": {
            "title": "Склад",
            "url": "https://example.com/warehouse",
        },
    }
    for source in raw["sources"].values():
        assert set(source) <= {"title", "url", "timezone"}
        assert "username_env" not in source
        assert "password_env" not in source

    retail = raw["profiles"]["retail"]
    assert retail["source"] == "shop"
    assert retail["title"] == "Фрукты"
    assert retail["long_names"] == "shorten"
    assert retail["upload_zero_price"] is True
    assert retail["selected_products"] == [PRODUCT_1, PRODUCT_2]
    assert "comment" not in retail
    assert raw["profiles"]["priced"]["source"] == "warehouse"
    assert raw["profiles"]["priced"]["missing_price"] == "skip"
    assert raw["profiles"]["priced"]["prices"] == {
        "entity": "InformationRegister_Prices",
        "product_key": "Nomenclature_Key",
        "value": "Price",
        "filter": "PriceType eq 'Retail'",
        "period": "Period",
        "missing_kg_price": "skip",
        "wrong_unit_price": "stop",
    }

    counter = raw["scales"]["counter"]
    assert counter["batch_upload"] is True
    assert counter["fast_load"] is True
    assert counter["lookup_new_plu_only"] is True
    assert counter["upload_descriptions"] is True
    assert counter["verify_item_code"] is False
    assert counter["verify_plu"] is False
    assert counter["verify_messages"] is False
    assert counter["udp_read_retries"] == 2
    assert "password_env" not in counter
    assert "token" not in counter
    archive = raw["scales"]["archive"]
    assert archive["enabled"] is False
    assert "password_env" not in archive
    assert "comment" not in archive

    assert raw["scale_groups"] == {
        "floor": {"name": "Торговый зал", "members": ["counter", "archive"]}
    }
    assert "admin" not in raw

    text = path.read_text(encoding="utf-8")
    for secret in (
        "real_user_ref",
        "real_source_password_ref",
        "real_warehouse_user_ref",
        "real_warehouse_password_ref",
        "real_scale_password_ref",
        "real_archive_password_ref",
        "must-not-be-exported",
        "deadbeef",
        "username_env",
        "password_env",
        SOURCE_USERNAME_REF,
        SOURCE_PASSWORD_REF,
        SCALE_PASSWORD_REF,
    ):
        assert secret not in text


def test_multi_source_roundtrip_keeps_explicit_relations_and_placeholders(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    export_settings(settings_data(), first)

    imported = cast(dict[str, Any], read_settings_export(first))
    assert "version" not in imported
    assert "source" not in imported
    assert set(imported) == {"sources", "profiles", "scales", "scale_groups"}
    assert set(imported["sources"]) == {"shop", "warehouse"}
    for source in imported["sources"].values():
        assert source["username_env"] == SOURCE_USERNAME_REF
        assert source["password_env"] == SOURCE_PASSWORD_REF
    assert imported["sources"]["shop"]["url"] == "https://example.com/shop"
    assert imported["sources"]["shop"]["title"] == "Магазин"
    assert imported["sources"]["shop"]["timezone"] == "Europe/Moscow"
    assert imported["sources"]["warehouse"]["url"] == "https://example.com/warehouse"
    assert imported["sources"]["warehouse"]["title"] == "Склад"
    assert "timezone" not in imported["sources"]["warehouse"]

    assert imported["profiles"]["retail"]["source"] == "shop"
    assert imported["profiles"]["priced"]["source"] == "warehouse"
    assert imported["profiles"]["retail"]["title"] == "Фрукты"
    assert imported["scales"]["counter"]["password_env"] == SCALE_PASSWORD_REF
    assert imported["scales"]["archive"]["password_env"] == SCALE_PASSWORD_REF

    parsed = parse_settings(imported)
    assert parsed is not None

    # Повторный экспорт импортированных настроек совпадает с исходным файлом:
    # заглушки не попадают в файл, а явные связи профилей сохраняются.
    export_settings(imported, second)
    assert json.loads(second.read_text(encoding="utf-8")) == json.loads(
        first.read_text(encoding="utf-8")
    )


def test_read_legacy_v1_converts_source_to_default(tmp_path: Path) -> None:
    path = tmp_path / "legacy.json"
    legacy = legacy_settings_data()
    path.write_text(
        json.dumps({"version": LEGACY_EXPORT_VERSION, **legacy}),
        encoding="utf-8",
    )

    imported = cast(dict[str, Any], read_settings_export(path))
    assert "version" not in imported
    assert "source" not in imported
    assert set(imported["sources"]) == {DEFAULT_SOURCE_ID}
    source = imported["sources"][DEFAULT_SOURCE_ID]
    assert source["url"] == "https://example.com/shop"
    assert source["title"] == "Магазин"
    assert source["timezone"] == "Europe/Moscow"
    assert source["username_env"] == SOURCE_USERNAME_REF
    assert source["password_env"] == SOURCE_PASSWORD_REF
    for profile in imported["profiles"].values():
        assert profile["source"] == DEFAULT_SOURCE_ID
    assert imported["scales"]["counter"]["password_env"] == SCALE_PASSWORD_REF
    parse_settings(imported)

    # Входной старый формат также экспортируется как канонический v2.
    exported = tmp_path / "exported.json"
    export_settings(legacy, exported)
    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["version"] == EXPORT_VERSION
    assert "source" not in raw
    assert set(raw["sources"]) == {DEFAULT_SOURCE_ID}
    assert raw["profiles"]["retail"]["source"] == DEFAULT_SOURCE_ID
    assert raw["profiles"]["priced"]["source"] == DEFAULT_SOURCE_ID


def test_read_rejects_dangling_profile_source(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["profiles"]["retail"]["source"] = "missing"
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    with pytest.raises(ValueError, match="не найден"):
        read_settings_export(path)


def test_read_rejects_v2_profile_without_source_even_for_single_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    del data["sources"]["warehouse"]
    data["profiles"]["priced"]["source"] = "shop"
    data["profiles"]["retail"].pop("source")
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    with pytest.raises(ValueError, match="не указан источник"):
        read_settings_export(path)


def test_export_rejects_v2_profile_without_source_even_for_single_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    del data["sources"]["warehouse"]
    data["profiles"]["priced"]["source"] = "shop"
    data["profiles"]["retail"].pop("source")

    with pytest.raises(ValueError, match="не указан источник"):
        export_settings(data, path)

    assert not path.exists()


def test_export_rejects_dangling_profile_source_without_writing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["profiles"]["retail"]["source"] = "missing"

    with pytest.raises(ValueError):
        export_settings(data, path)

    assert not path.exists()


def test_export_rejects_invalid_source_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["sources"]["shop"].pop("password_env")

    with pytest.raises(ValueError, match="password_env"):
        export_settings(data, path)

    assert not path.exists()


def test_read_drops_unknown_fields_before_validation(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["sources"]["shop"]["username_env"] = "attacker-ref"
    data["sources"]["shop"]["password_env"] = "attacker-ref"
    data["sources"]["shop"]["admin"] = {"hash": "must-not-be-returned"}
    data["profiles"]["retail"]["password"] = "must-not-be-returned"
    data["scales"]["counter"]["username_env"] = "must-not-be-returned"
    data["scales"]["counter"]["password_env"] = "attacker-ref"
    data["scale_groups"]["floor"]["password"] = "must-not-be-returned"
    data["admin"] = {"salt": "must-not-be-returned"}
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    imported = cast(dict[str, Any], read_settings_export(path))

    assert imported["sources"]["shop"]["username_env"] == SOURCE_USERNAME_REF
    assert imported["sources"]["shop"]["password_env"] == SOURCE_PASSWORD_REF
    assert imported["sources"]["warehouse"]["username_env"] == SOURCE_USERNAME_REF
    assert imported["sources"]["warehouse"]["password_env"] == SOURCE_PASSWORD_REF
    assert "admin" not in imported["sources"]["shop"]
    assert "password" not in imported["profiles"]["retail"]
    assert imported["scales"]["counter"]["password_env"] == SCALE_PASSWORD_REF
    assert "username_env" not in imported["scales"]["counter"]
    assert "password" not in imported["scale_groups"]["floor"]
    assert "admin" not in imported
    parsed = parse_settings(imported)
    assert parsed is not None


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@example.com/base",
        "https://example.com/base?token=secret",
        "https://example.com/base#access_token=secret",
        "https://example.com/base\r\nX-Injected: secret",
    ],
)
def test_export_rejects_unsafe_source_urls_without_writing(
    tmp_path: Path, url: str
) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["sources"]["shop"]["url"] = url

    with pytest.raises(ValueError):
        export_settings(data, path)

    assert not path.exists()


def test_export_validates_every_source_url(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["sources"]["warehouse"]["url"] = "https://example.com/base?token=secret"

    with pytest.raises(ValueError):
        export_settings(data, path)

    assert not path.exists()


def test_read_rejects_unsafe_source_url(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["sources"]["warehouse"]["url"] = "https://user:secret@example.com/base"
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    with pytest.raises(ValueError):
        read_settings_export(path)


def test_export_keeps_valid_one_c_source_url(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["sources"]["shop"]["url"] = (
        "https://example.com/publication/odata/standard.odata"
    )
    export_settings(data, path)

    assert (
        json.loads(path.read_text(encoding="utf-8"))["sources"]["shop"]["url"]
        == "https://example.com/publication/odata/standard.odata"
    )


def _put(data: dict[str, Any], path: tuple[str, ...], value: object) -> None:
    target: Any = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("sources", "shop", "timezone"), ["Europe/Moscow"]),
        (("sources", "shop", "timezone"), {"name": "Europe/Moscow"}),
        (("sources", "shop", "title"), ["Магазин"]),
        (("profiles", "retail", "source"), ["shop"]),
        (("profiles", "retail", "filter"), {"nested": "IsWeighted eq true"}),
        (("profiles", "retail", "title"), ["Фрукты"]),
        (("profiles", "retail", "selected_products"), [[PRODUCT_1]]),
        (("profiles", "retail", "selected_products"), [42]),
        (("profiles", "priced", "prices", "value"), ["Price"]),
        (("scales", "archive", "host"), {"nested": "127.0.0.2"}),
        (("scales", "archive", "host"), 127),
        (("scales", "archive", "name"), ["Архив"]),
        (("scales", "archive", "port"), {"value": 1112}),
        (("scales", "archive", "enabled"), "false"),
        (("scale_groups", "floor", "members"), [["counter"]]),
        (("scale_groups", "floor", "members"), ["counter", 42]),
    ],
)
def test_export_rejects_nested_or_wrongly_typed_allowlisted_values(
    tmp_path: Path, path: tuple[str, ...], value: object
) -> None:
    export_path = tmp_path / "settings-export.json"
    data = settings_data()
    _put(data, path, value)

    with pytest.raises(ValueError):
        export_settings(data, export_path)

    assert not export_path.exists()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("sources", "shop", "timezone"), ["Europe/Moscow"]),
        (("sources", "shop", "title"), ["Магазин"]),
        (("profiles", "retail", "source"), ["shop"]),
        (("profiles", "retail", "filter"), {"nested": "IsWeighted eq true"}),
        (("profiles", "retail", "selected_products"), [[PRODUCT_1]]),
        (("profiles", "priced", "prices", "value"), ["Price"]),
        # Отключённые весы не проверяются parse_settings, поэтому форма полей
        # должна проверяться до возврата данных интерфейсу.
        (("scales", "archive", "host"), {"nested": "127.0.0.2"}),
        (("scales", "archive", "name"), ["Архив"]),
        (("scales", "archive", "port"), {"value": 1112}),
        (("scale_groups", "floor", "members"), [["counter"]]),
    ],
)
def test_read_rejects_nested_or_wrongly_typed_allowlisted_values(
    tmp_path: Path, path: tuple[str, ...], value: object
) -> None:
    export_path = tmp_path / "settings-export.json"
    data = settings_data()
    _put(data, path, value)
    export_path.write_text(
        json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8"
    )

    with pytest.raises(ValueError):
        read_settings_export(export_path)


def test_read_accepts_string_ports_from_saved_gui_settings(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["scales"]["archive"]["port"] = "1112"
    data["scales"]["archive"]["local_port"] = "0"
    export_settings(data, path)

    archived = json.loads(path.read_text(encoding="utf-8"))["scales"]["archive"]
    assert archived["port"] == "1112"
    assert archived["local_port"] == "0"


def test_read_rejects_deeply_nested_json(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    path.write_text(
        '{"version":1,"source":{},"profiles":{},"extra":'
        + "[" * 50000
        + "]" * 50000
        + "}",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="глубок"):
        read_settings_export(path)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"version": "1"},
        {"version": True},
        {"version": EXPORT_VERSION},
        {"version": EXPORT_VERSION, "sources": [], "profiles": {}},
        {"version": EXPORT_VERSION, "source": {}, "profiles": {}},
        {"version": EXPORT_VERSION, "sources": {}, "profiles": {}},
        {"version": LEGACY_EXPORT_VERSION, "source": [], "profiles": {}},
        {"version": LEGACY_EXPORT_VERSION, "sources": {}, "profiles": {}},
        {"version": 3, "sources": {}, "profiles": {}},
        {"version": 999, "sources": {}, "profiles": {}},
        [],
    ],
)
def test_read_rejects_bad_shape_or_version(tmp_path: Path, payload: object) -> None:
    path = tmp_path / "settings-export.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError):
        read_settings_export(path)


def test_read_rejects_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ValueError):
        read_settings_export(path)


def test_read_validates_config_after_using_placeholders(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["scales"]["second"] = {
        "name": "Второй",
        "host": "127.0.0.1",
        "port": 1111,
        "profile": "retail",
        "enabled": True,
    }
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    with pytest.raises(ValueError, match="адрес уже назначен"):
        read_settings_export(path)


def test_export_and_read_do_not_touch_local_settings(tmp_path: Path) -> None:
    local = tmp_path / "settings.json"
    local.write_text('{"local":"must stay"}', encoding="utf-8")
    export_path = tmp_path / "settings-export.json"

    export_settings(settings_data(), export_path)
    read_settings_export(export_path)

    assert local.read_text(encoding="utf-8") == '{"local":"must stay"}'
