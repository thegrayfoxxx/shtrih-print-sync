import json
import tomllib
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest

from shtrih_print_sync.domain.settings import DEFAULT_SOURCE_ID, MissingSku
from shtrih_print_sync.infrastructure.storage.config import (
    load_settings,
    parse_settings,
)
from shtrih_print_sync.infrastructure.storage.migrations import (
    normalize_mappings,
    normalize_sources,
)
from shtrih_print_sync.infrastructure.storage.transfer import (
    EXPORT_VERSION,
    LEGACY_EXPORT_VERSION,
    MAPPING_V5_EXPORT_VERSION,
    PREVIOUS_EXPORT_VERSION,
    PROFILE_V4_EXPORT_VERSION,
    PROFILE_V6_EXPORT_VERSION,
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
        "mappings": {
            "retail_mapping": {
                "source": "shop",
                "title": "Основные поля",
                "entity": "Catalog_Goods",
                "plu": "PLU",
                "code": "Code",
                "name": "Description",
                "price": "Price",
                "comment": "unknown mapping field",
            },
            "priced_mapping": {
                "source": "warehouse",
                "title": "Складские поля",
                "entity": "Catalog_Goods",
                "plu": "PLU",
                "code": "Code",
                "name": "Description",
                "product_key": "Ref_Key",
                "prices": {
                    "entity": "InformationRegister_Prices",
                    "product_key": "Nomenclature_Key",
                    "value": "Price",
                    "period": "Period",
                    "comment": "unknown mapping prices field",
                },
                "secret": "must-not-be-exported",
            },
        },
        "profiles": {
            "retail": {
                "source": "shop",
                "mapping": "retail_mapping",
                "filter": "IsWeighted eq true",
                "title": "Фрукты",
                "long_names": "shorten",
                "selected_products": [PRODUCT_1, PRODUCT_2],
                "upload_zero_price": True,
                "comment": "unknown profile field",
            },
            "priced": {
                "source": "warehouse",
                "mapping": "priced_mapping",
                "filter": "IsWeighted eq true",
                "missing_price": "skip",
                "prices": {
                    "filter": "PriceType eq 'Retail'",
                    "missing_kg_price": "skip",
                    "wrong_unit_price": "stop",
                    "comment": "unknown profile prices field",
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


def old_v2_settings_data() -> dict[str, Any]:
    """Формат версии 2: технические и бизнес-поля вместе в профиле."""
    return {
        "sources": {
            "shop": {
                "title": "Магазин",
                "url": "https://example.com/shop",
                "timezone": "Europe/Moscow",
                "username_env": "real_user_ref",
                "password_env": "real_source_password_ref",
            },
            "warehouse": {
                "title": "Склад",
                "url": "https://example.com/warehouse",
                "username_env": "real_warehouse_user_ref",
                "password_env": "real_warehouse_password_ref",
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
                },
            },
        },
        "scales": {
            "counter": {
                "name": "Прилавок",
                "host": "127.0.0.1",
                "port": 1111,
                "password_env": "real_scale_password_ref",
                "profile": "retail",
            }
        },
        "scale_groups": {},
    }


def legacy_v1_settings_data() -> dict[str, Any]:
    data = old_v2_settings_data()
    sources = data.pop("sources")
    source = dict(sources["shop"])
    source.pop("title")
    data["source"] = source
    data["profiles"] = {"retail": data["profiles"]["retail"]}
    data["profiles"]["retail"].pop("source")
    return data


def test_export_is_v5_canonical_with_mappings_and_sanitized(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    export_settings(settings_data(), path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == EXPORT_VERSION
    assert EXPORT_VERSION == MAPPING_V5_EXPORT_VERSION == 5
    assert PROFILE_V4_EXPORT_VERSION == 4
    assert set(raw) == {
        "version",
        "sources",
        "mappings",
        "profiles",
        "scales",
        "scale_groups",
    }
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

    assert raw["mappings"] == {
        "retail_mapping": {
            "source": "shop",
            "title": "Основные поля",
            "entity": "Catalog_Goods",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
        },
        "priced_mapping": {
            "source": "warehouse",
            "title": "Складские поля",
            "entity": "Catalog_Goods",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "product_key": "Ref_Key",
            "prices": {
                "entity": "InformationRegister_Prices",
                "product_key": "Nomenclature_Key",
                "value": "Price",
                "period": "Period",
            },
        },
    }

    assert raw["profiles"] == {
        "retail": {
            "source": "shop",
            "mapping": "retail_mapping",
            "filter": "IsWeighted eq true",
            "title": "Фрукты",
            "long_names": "shorten",
            "selected_products": [PRODUCT_1, PRODUCT_2],
            "upload_zero_price": True,
        },
        "priced": {
            "source": "warehouse",
            "mapping": "priced_mapping",
            "filter": "IsWeighted eq true",
            "missing_price": "skip",
            "prices": {
                "filter": "PriceType eq 'Retail'",
                "missing_kg_price": "skip",
                "wrong_unit_price": "stop",
            },
        },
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


def test_multi_source_mapping_roundtrip_keeps_relations_and_placeholders(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    export_settings(settings_data(), first)

    imported = cast(dict[str, Any], read_settings_export(first))
    assert "version" not in imported
    assert "source" not in imported
    assert set(imported) == {
        "sources",
        "mappings",
        "profiles",
        "scales",
        "scale_groups",
    }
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

    assert set(imported["mappings"]) == {"retail_mapping", "priced_mapping"}
    assert imported["mappings"]["retail_mapping"]["source"] == "shop"
    assert imported["mappings"]["retail_mapping"]["price"] == "Price"
    assert imported["mappings"]["priced_mapping"]["source"] == "warehouse"
    assert imported["mappings"]["priced_mapping"]["prices"] == {
        "entity": "InformationRegister_Prices",
        "product_key": "Nomenclature_Key",
        "value": "Price",
        "period": "Period",
    }

    assert imported["profiles"]["retail"]["source"] == "shop"
    assert imported["profiles"]["retail"]["mapping"] == "retail_mapping"
    assert imported["profiles"]["priced"]["source"] == "warehouse"
    assert imported["profiles"]["priced"]["mapping"] == "priced_mapping"
    assert imported["profiles"]["priced"]["prices"] == {
        "filter": "PriceType eq 'Retail'",
        "missing_kg_price": "skip",
        "wrong_unit_price": "stop",
    }
    assert imported["scales"]["counter"]["password_env"] == SCALE_PASSWORD_REF
    assert imported["scales"]["archive"]["password_env"] == SCALE_PASSWORD_REF

    parsed = parse_settings(imported)
    assert parsed is not None

    # Повторный экспорт импортированных настроек совпадает с исходным файлом:
    # заглушки не попадают в файл, а явные ссылки и mappings сохраняются.
    export_settings(imported, second)
    assert json.loads(second.read_text(encoding="utf-8")) == json.loads(
        first.read_text(encoding="utf-8")
    )


def test_read_v2_export_migrates_profiles_into_mappings(tmp_path: Path) -> None:
    path = tmp_path / "v2.json"
    path.write_text(
        json.dumps({"version": PREVIOUS_EXPORT_VERSION, **old_v2_settings_data()}),
        encoding="utf-8",
    )

    imported = cast(dict[str, Any], read_settings_export(path))
    assert "version" not in imported
    assert set(imported) == {
        "sources",
        "mappings",
        "profiles",
        "scales",
        "scale_groups",
    }
    assert imported["sources"]["shop"]["username_env"] == SOURCE_USERNAME_REF
    assert imported["sources"]["warehouse"]["password_env"] == SOURCE_PASSWORD_REF

    assert len(imported["mappings"]) == 2
    retail = imported["profiles"]["retail"]
    assert retail["source"] == "shop"
    assert retail["mapping"] in imported["mappings"]
    assert "entity" not in retail
    assert "plu" not in retail
    assert "price" not in retail
    retail_mapping = imported["mappings"][retail["mapping"]]
    assert retail_mapping["source"] == "shop"
    assert retail_mapping["entity"] == "Catalog_Goods"
    assert retail_mapping["plu"] == "PLU"
    assert retail_mapping["code"] == "Code"
    assert retail_mapping["name"] == "Description"
    assert retail_mapping["price"] == "Price"
    assert retail["filter"] == "IsWeighted eq true"
    assert retail["title"] == "Фрукты"
    assert retail["selected_products"] == [PRODUCT_1, PRODUCT_2]

    priced = imported["profiles"]["priced"]
    assert priced["source"] == "warehouse"
    priced_mapping = imported["mappings"][priced["mapping"]]
    assert priced_mapping["source"] == "warehouse"
    assert priced_mapping["product_key"] == "Ref_Key"
    assert priced_mapping["prices"] == {
        "entity": "InformationRegister_Prices",
        "product_key": "Nomenclature_Key",
        "value": "Price",
        "period": "Period",
    }
    assert priced["filter"] == "IsWeighted eq true"
    assert priced["missing_price"] == "skip"
    assert priced["prices"] == {
        "filter": "PriceType eq 'Retail'",
        "missing_kg_price": "skip",
        "wrong_unit_price": "stop",
    }

    parse_settings(imported)
    exported = tmp_path / "migrated.json"
    export_settings(imported, exported)
    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["version"] == EXPORT_VERSION
    assert raw["mappings"] == imported["mappings"]


def test_read_legacy_v1_converts_source_and_migrates_mapping(tmp_path: Path) -> None:
    path = tmp_path / "legacy.json"
    legacy = legacy_v1_settings_data()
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
    assert source["timezone"] == "Europe/Moscow"
    assert source["username_env"] == SOURCE_USERNAME_REF
    assert source["password_env"] == SOURCE_PASSWORD_REF
    assert "title" not in source

    retail = imported["profiles"]["retail"]
    assert retail["source"] == DEFAULT_SOURCE_ID
    assert retail["mapping"] in imported["mappings"]
    mapping = imported["mappings"][retail["mapping"]]
    assert mapping["source"] == DEFAULT_SOURCE_ID
    assert mapping["entity"] == "Catalog_Goods"
    assert mapping["plu"] == "PLU"
    assert mapping["price"] == "Price"
    assert "entity" not in retail
    assert imported["scales"]["counter"]["password_env"] == SCALE_PASSWORD_REF
    parse_settings(imported)

    # Входной старый формат также экспортируется как канонический.
    exported = tmp_path / "exported.json"
    export_settings(legacy, exported)
    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["version"] == EXPORT_VERSION
    assert "source" not in raw
    assert set(raw["sources"]) == {DEFAULT_SOURCE_ID}
    assert raw["profiles"]["retail"]["source"] == DEFAULT_SOURCE_ID
    assert raw["profiles"]["retail"]["mapping"] in raw["mappings"]
    assert raw["mappings"][raw["profiles"]["retail"]["mapping"]]["source"] == (
        DEFAULT_SOURCE_ID
    )


def test_export_v2_input_migrates_to_canonical_format(tmp_path: Path) -> None:
    path = tmp_path / "exported.json"
    export_settings(old_v2_settings_data(), path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == EXPORT_VERSION
    assert set(raw) == {
        "version",
        "sources",
        "mappings",
        "profiles",
        "scales",
        "scale_groups",
    }
    assert len(raw["mappings"]) == 2
    for profile in raw["profiles"].values():
        assert "entity" not in profile
        assert "plu" not in profile
        assert "source" in profile
        assert profile["mapping"] in raw["mappings"]


def test_v3_fixed_selection_and_v4_exclusions_remain_distinct(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    path.write_text(json.dumps({"version": 3, **data}), encoding="utf-8")
    legacy_profile = parse_settings(read_settings_export(path)).profiles["retail"]
    assert legacy_profile.selected_products == (PRODUCT_1, PRODUCT_2)
    assert not legacy_profile.excluded_products

    retail = data["profiles"]["retail"]
    retail.pop("selected_products")
    retail["excluded_products"] = [PRODUCT_1]
    retail["allow_zero_price"] = True
    retail["product_groups"] = [PRODUCT_2]
    retail["include_subgroups"] = True
    export_settings(data, path)
    profile = parse_settings(read_settings_export(path)).profiles["retail"]
    assert profile.selected_products is None
    assert profile.excluded_products == (PRODUCT_1,)
    assert profile.allow_zero_price
    assert profile.product_groups == (PRODUCT_2,)
    assert profile.include_subgroups

    path.write_text(json.dumps({"version": 3, **data}), encoding="utf-8")
    with pytest.raises(ValueError, match="требуют формата экспорта версии 4"):
        read_settings_export(path)

    retail["selected_products"] = [PRODUCT_2]
    with pytest.raises(ValueError, match="либо список товаров"):
        export_settings(data, path)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("profiles", "retail", "mapping"), "missing_mapping"),
        (("profiles", "retail", "source"), "missing_source"),
        (("profiles", "retail", "source"), "warehouse"),
        (("mappings", "retail_mapping", "source"), "missing_source"),
        (("profiles", "retail", "mapping"), ""),
        (("profiles", "retail", "mapping"), ["retail_mapping"]),
        (("profiles", "retail", "source"), None),
        (("mappings", "retail_mapping", "source"), 42),
    ],
)
def test_read_v3_rejects_dangling_cross_source_and_malformed_refs(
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


@pytest.mark.parametrize(
    ("section", "key", "field"),
    [
        ("mappings", "retail_mapping", "source"),
        ("profiles", "retail", "source"),
        ("profiles", "retail", "mapping"),
    ],
)
def test_read_v3_rejects_missing_refs(
    tmp_path: Path, section: str, key: str, field: str
) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data[section][key].pop(field)
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    with pytest.raises(ValueError):
        read_settings_export(path)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["profiles"]["retail"].__setitem__("entity", "Catalog_Goods"),
        lambda data: data["profiles"]["retail"].__setitem__("plu", "PLU"),
        lambda data: data["profiles"]["priced"]["prices"].__setitem__("value", "Price"),
        lambda data: data["profiles"]["priced"]["prices"].__setitem__(
            "product_key", "Nomenclature_Key"
        ),
        lambda data: data["mappings"]["priced_mapping"]["prices"].__setitem__(
            "filter", "PriceType eq 'Retail'"
        ),
        lambda data: data["mappings"]["priced_mapping"]["prices"].__setitem__(
            "wrong_unit_price", "stop"
        ),
    ],
)
def test_v3_rejects_mixed_technical_and_business_fields(
    tmp_path: Path, mutate: Any
) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    mutate(data)
    path.write_text(json.dumps({"version": EXPORT_VERSION, **data}), encoding="utf-8")

    with pytest.raises(ValueError):
        read_settings_export(path)
    with pytest.raises(ValueError):
        export_settings(data, tmp_path / "must-not-exist.json")
    assert not (tmp_path / "must-not-exist.json").exists()


def test_v3_roundtrip_preserves_profile_price_kind_title_only(
    tmp_path: Path,
) -> None:
    exported = tmp_path / "exported.json"
    reexported = tmp_path / "reexported.json"
    data = settings_data()
    data["profiles"]["retail"]["price_kind_title"] = "Розничная"
    data["mappings"]["retail_mapping"]["price_kind_title"] = "не хранить в mappings"
    export_settings(data, exported)

    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["profiles"]["retail"]["price_kind_title"] == "Розничная"
    assert "price_kind_title" not in raw["mappings"]["retail_mapping"]

    imported = cast(dict[str, Any], read_settings_export(exported))
    assert imported["profiles"]["retail"]["price_kind_title"] == "Розничная"
    assert "price_kind_title" not in imported["mappings"]["retail_mapping"]
    parse_settings(imported)

    export_settings(imported, reexported)
    assert json.loads(reexported.read_text(encoding="utf-8")) == raw


def test_export_rejects_v3_dangling_refs_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "settings-export.json"
    data = settings_data()
    data["profiles"]["retail"]["mapping"] = "missing"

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
    data["mappings"]["retail_mapping"]["password_env"] = "attacker-ref"
    data["mappings"]["retail_mapping"]["token"] = "must-not-be-returned"
    data["mappings"]["priced_mapping"]["prices"]["secret"] = "must-not-be-returned"
    data["profiles"]["retail"]["password"] = "must-not-be-returned"
    data["profiles"]["priced"]["prices"]["secret"] = "must-not-be-returned"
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
    assert "password_env" not in imported["mappings"]["retail_mapping"]
    assert "token" not in imported["mappings"]["retail_mapping"]
    assert "secret" not in imported["mappings"]["priced_mapping"]["prices"]
    assert "password" not in imported["profiles"]["retail"]
    assert "secret" not in imported["profiles"]["priced"]["prices"]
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
        "https://999.1.1.1/base",
        "https://[::1/base",
        "http://example.org:8080/base",
        "https://example.org:/base",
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


@pytest.mark.parametrize("port", ["", "0", "65536", "99999", "abc", "-1", "1.5"])
def test_invalid_publication_port_is_rejected_before_transfer(tmp_path, port):
    data = settings_data()
    data["sources"]["shop"]["url"] = f"https://example.org:{port}/base"
    path = tmp_path / "settings.json"
    original = json.dumps({"version": 5, **data})
    path.write_text(original, encoding="utf-8")
    for action in (
        lambda: parse_settings(data),
        lambda: export_settings(data, path),
        lambda: read_settings_export(path),
    ):
        with pytest.raises(ValueError, match="порт"):
            action()
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "server",
    ["http://[::1]:1", "https://[2001:db8::1]:65535", "https://example.org:443"],
)
def test_publication_port_roundtrip(tmp_path, server):
    data = settings_data()
    data["sources"]["shop"]["url"] = f"{server}/base/odata/standard.odata"
    path = tmp_path / "settings.json"
    export_settings(data, path)
    source = parse_settings(read_settings_export(path)).sources["shop"]
    assert (source.server, source.publication) == (server, "base")


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "bad"},
        {"profile": "missing"},
        {"port": 0},
        {"port": 65536},
        {"local_port": -1},
        {"transport": "other"},
        {"timeout": 0},
        {"name": ""},
    ],
)
def test_old_disabled_scale_can_be_read_but_must_be_repaired(tmp_path, changes):
    data = settings_data()
    data["scales"]["archive"].update(changes)
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"version": 5, **data}), encoding="utf-8")
    settings = parse_settings(read_settings_export(path))
    assert set(settings.disabled_scale_errors) == {"archive"}
    assert set(settings.scales) == {"counter"}
    assert "archive" in settings.scale_groups["floor"].members
    with pytest.raises(ValueError, match="archive"):
        export_settings(data, tmp_path / "new.json")
    assert not (tmp_path / "new.json").exists()
    data["scales"]["archive"]["enabled"] = True
    with pytest.raises(ValueError):
        parse_settings(data)


def test_duplicate_endpoint_only_conflicts_when_both_enabled():
    data = settings_data()
    archive = data["scales"]["archive"]
    archive.update(host="127.0.0.1", port=1111)
    assert not parse_settings(data).disabled_scale_errors
    archive["enabled"] = True
    with pytest.raises(ValueError, match="уже назначен"):
        parse_settings(data)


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
        (("mappings", "retail_mapping", "source"), ["shop"]),
        (("mappings", "retail_mapping", "entity"), {"nested": "Catalog_Goods"}),
        (("mappings", "retail_mapping", "title"), ["Основные поля"]),
        (
            ("mappings", "priced_mapping", "prices", "entity"),
            ["InformationRegister_Prices"],
        ),
        (("mappings", "priced_mapping", "prices", "period"), {"value": "Period"}),
        (("profiles", "retail", "source"), ["shop"]),
        (("profiles", "retail", "mapping"), ["retail_mapping"]),
        (("profiles", "retail", "filter"), {"nested": "IsWeighted eq true"}),
        (("profiles", "retail", "title"), ["Фрукты"]),
        (("profiles", "retail", "price_kind_title"), ["Розничная"]),
        (("profiles", "retail", "selected_products"), [[PRODUCT_1]]),
        (("profiles", "retail", "selected_products"), [42]),
        (("profiles", "retail", "missing_sku"), ["skip"]),
        (("mappings", "retail_mapping", "description_field"), True),
        (("mappings", "retail_mapping", "shelf_life_field"), {"nested": "Срок"}),
        (("mappings", "retail_mapping", "shelf_life_unit_field"), False),
        (("mappings", "retail_mapping", "shelf_life_unit"), True),
        (("profiles", "priced", "prices", "filter"), ["PriceType eq 'Retail'"]),
        (("profiles", "priced", "prices", "wrong_unit_price"), {"value": "stop"}),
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
        (("mappings", "retail_mapping", "entity"), ["Catalog_Goods"]),
        (("mappings", "retail_mapping", "title"), ["Основные поля"]),
        (("mappings", "priced_mapping", "prices", "value"), ["Price"]),
        (("profiles", "retail", "source"), ["shop"]),
        (("profiles", "retail", "mapping"), ["retail_mapping"]),
        (("profiles", "retail", "filter"), {"nested": "IsWeighted eq true"}),
        (("profiles", "retail", "price_kind_title"), ["Розничная"]),
        (("profiles", "retail", "selected_products"), [[PRODUCT_1]]),
        (("profiles", "retail", "missing_sku"), ["skip"]),
        (("mappings", "retail_mapping", "description_field"), True),
        (("mappings", "retail_mapping", "shelf_life_field"), {"nested": "Срок"}),
        (("mappings", "retail_mapping", "shelf_life_unit_field"), False),
        (("mappings", "retail_mapping", "shelf_life_unit"), True),
        (("profiles", "priced", "prices", "filter"), ["PriceType eq 'Retail'"]),
        (("profiles", "priced", "prices", "missing_kg_price"), {"value": "skip"}),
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
        {"version": "3"},
        {"version": True},
        {"version": EXPORT_VERSION},
        {"version": EXPORT_VERSION, "sources": [], "mappings": {}, "profiles": {}},
        {"version": EXPORT_VERSION, "sources": {}, "profiles": {}},
        {"version": EXPORT_VERSION, "sources": {}, "mappings": {}, "profiles": {}},
        {"version": EXPORT_VERSION, "source": {}, "mappings": {}, "profiles": {}},
        {"version": PREVIOUS_EXPORT_VERSION, "sources": [], "profiles": {}},
        {
            "version": PREVIOUS_EXPORT_VERSION,
            "source": {},
            "profiles": {},
        },
        {"version": LEGACY_EXPORT_VERSION, "source": [], "profiles": {}},
        {"version": LEGACY_EXPORT_VERSION, "sources": {}, "profiles": {}},
        {"version": 4, "sources": {}, "mappings": {}, "profiles": {}},
        {"version": 999, "sources": {}, "mappings": {}, "profiles": {}},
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


def test_v5_roundtrip_preserves_missing_sku_and_mapping_read_fields(
    tmp_path: Path,
) -> None:
    data = settings_data()
    data["mappings"]["retail_mapping"].update(
        {
            "description_field": "Описание",
            "shelf_life_field": "СрокХранения",
            "shelf_life_unit": "months",
        }
    )
    data["mappings"]["priced_mapping"].update(
        {
            "description_field": False,
            "shelf_life_field": "СрокХранения",
            "shelf_life_unit_field": "ЕдиницаСрока",
        }
    )
    data["profiles"]["retail"]["missing_sku"] = "skip"
    data["profiles"]["priced"]["missing_sku"] = "stop"
    data["scales"]["counter"]["upload_shelf_life"] = False

    exported = tmp_path / "exported-v5.json"
    reexported = tmp_path / "reexported-v5.json"
    export_settings(data, exported)

    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["version"] == 5
    assert raw["mappings"]["retail_mapping"]["description_field"] == "Описание"
    assert raw["mappings"]["retail_mapping"]["shelf_life_field"] == "СрокХранения"
    assert raw["mappings"]["retail_mapping"]["shelf_life_unit"] == "months"
    assert "shelf_life_unit_field" not in raw["mappings"]["retail_mapping"]
    priced_mapping = raw["mappings"]["priced_mapping"]
    assert priced_mapping["description_field"] is False
    assert priced_mapping["shelf_life_field"] == "СрокХранения"
    assert priced_mapping["shelf_life_unit_field"] == "ЕдиницаСрока"
    assert "shelf_life_unit" not in priced_mapping
    assert raw["profiles"]["retail"]["missing_sku"] == "skip"
    assert raw["profiles"]["priced"]["missing_sku"] == "stop"

    imported = cast(dict[str, Any], read_settings_export(exported))
    assert imported["mappings"] == raw["mappings"]
    assert imported["profiles"]["retail"]["missing_sku"] == "skip"
    assert imported["profiles"]["priced"]["missing_sku"] == "stop"
    parsed = parse_settings(imported)
    assert not parsed.scales["counter"].upload_shelf_life
    retail = parsed.profiles["retail"]
    assert retail.missing_sku is MissingSku.SKIP
    assert retail.description_field == "Описание"
    assert retail.description_field_required is True
    assert retail.shelf_life_field == "СрокХранения"
    assert retail.shelf_life_field_required is True
    assert retail.shelf_life_unit == "months"
    assert retail.shelf_life_unit_field is None
    priced = parsed.profiles["priced"]
    assert priced.missing_sku is MissingSku.STOP
    assert priced.description_field is None
    assert priced.description_field_required is False
    assert priced.shelf_life_field == "СрокХранения"
    assert priced.shelf_life_unit_field == "ЕдиницаСрока"
    assert priced.shelf_life_unit is None

    export_settings(imported, reexported)
    assert json.loads(reexported.read_text(encoding="utf-8")) == raw


def test_read_v4_export_imports_with_legacy_unf_defaults_and_reexports_v5(
    tmp_path: Path,
) -> None:
    data = settings_data()
    data["mappings"]["retail_mapping"]["entity"] = "Catalog_Номенклатура"
    retail = data["profiles"]["retail"]
    retail.pop("selected_products")
    retail.update(
        {
            "excluded_products": [PRODUCT_1],
            "allow_zero_price": True,
            "product_groups": [PRODUCT_2],
            "include_subgroups": True,
        }
    )
    path = tmp_path / "v4-export.json"
    path.write_text(json.dumps({"version": 4, **data}), encoding="utf-8")

    imported = cast(dict[str, Any], read_settings_export(path))

    assert "missing_sku" not in imported["profiles"]["retail"]
    assert "description_field" not in imported["mappings"]["retail_mapping"]
    assert "shelf_life_field" not in imported["mappings"]["retail_mapping"]
    parsed = parse_settings(imported)
    profile = parsed.profiles["retail"]
    assert profile.missing_sku is MissingSku.STOP
    assert profile.description_field == "Комментарий"
    assert profile.description_field_required is False
    assert profile.shelf_life_field == "СрокГодности"
    assert profile.shelf_life_unit_field == "ЕдиницаИзмеренияСрокаГодности"
    assert profile.shelf_life_field_required is False
    assert profile.excluded_products == (PRODUCT_1,)
    assert profile.allow_zero_price is True
    assert profile.product_groups == (PRODUCT_2,)
    assert profile.include_subgroups is True

    exported = tmp_path / "reexported.json"
    export_settings(imported, exported)
    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["version"] == 5
    assert "missing_sku" not in raw["profiles"]["retail"]
    assert "description_field" not in raw["mappings"]["retail_mapping"]


@pytest.mark.parametrize("version", [3, 4])
@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["profiles"]["retail"].__setitem__("missing_sku", "skip"),
        lambda data: data["mappings"]["retail_mapping"].__setitem__(
            "description_field", "Описание"
        ),
        lambda data: data["mappings"]["retail_mapping"].update(
            {"description_field": False}
        ),
        lambda data: data["mappings"]["retail_mapping"].update(
            {"shelf_life_field": "СрокХранения", "shelf_life_unit": "days"}
        ),
        lambda data: data["mappings"]["retail_mapping"].update(
            {
                "shelf_life_field": "СрокХранения",
                "shelf_life_unit_field": "ЕдиницаСрока",
            }
        ),
    ],
)
def test_older_exports_reject_v5_fields_requiring_version_5(
    tmp_path: Path, version: int, mutate: Any
) -> None:
    path = tmp_path / "old-version.json"
    data = settings_data()
    mutate(data)
    path.write_text(json.dumps({"version": version, **data}), encoding="utf-8")

    with pytest.raises(ValueError, match="версии 5"):
        read_settings_export(path)


@pytest.mark.parametrize("version", [1, 2])
def test_v1_and_v2_reject_v5_fields_instead_of_migrating_silently(
    tmp_path: Path, version: int
) -> None:
    path = tmp_path / "legacy-v5-field.json"
    if version == 1:
        data = legacy_v1_settings_data()
        data["profiles"]["retail"]["missing_sku"] = "skip"
    else:
        data = old_v2_settings_data()
        data["profiles"]["retail"]["description_field"] = "Описание"
    path.write_text(json.dumps({"version": version, **data}), encoding="utf-8")

    with pytest.raises(ValueError, match="версии 5"):
        read_settings_export(path)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["profiles"]["retail"].__setitem__("missing_sku", "zero"),
        lambda data: data["mappings"]["retail_mapping"].__setitem__(
            "shelf_life_field", "СрокХранения"
        ),
        lambda data: data["mappings"]["retail_mapping"].update(
            {
                "shelf_life_field": "СрокХранения",
                "shelf_life_unit": "days",
                "shelf_life_unit_field": "ЕдиницаСрока",
            }
        ),
    ],
)
def test_export_rejects_invalid_v5_settings_atomically(
    tmp_path: Path, mutate: Any
) -> None:
    path = tmp_path / "must-not-exist.json"
    data = settings_data()
    mutate(data)

    with pytest.raises(ValueError):
        export_settings(data, path)

    assert not path.exists()


def multiple_sku_settings_data(value: str) -> dict[str, Any]:
    data = settings_data()
    mapping = data["mappings"]["retail_mapping"]
    mapping.pop("plu")
    mapping.pop("code")
    mapping["product_key"] = "Ref_Key"
    mapping["exchange_rule"] = "11111111-1111-1111-1111-111111111111"
    data["profiles"]["retail"]["multiple_sku"] = value
    return data


@pytest.mark.parametrize("version", range(1, 7))
def test_single_normalization_preserves_import_models(tmp_path: Path, version: int):
    data = settings_data()
    if version == 1:
        data = legacy_v1_settings_data()
    elif version == 2:
        data = old_v2_settings_data()
    elif version == 4:
        data["profiles"]["retail"]["allow_zero_price"] = False
    elif version == 5:
        data["mappings"]["retail_mapping"]["description_field"] = False
    elif version == 6:
        data = multiple_sku_settings_data("stop")
    original = deepcopy(data)
    expected = normalize_mappings(normalize_sources(data))
    assert normalize_mappings(data) == normalize_mappings(expected) == expected
    assert data == original
    path = tmp_path / "export.json"
    path.write_text(json.dumps({"version": version, **data}), encoding="utf-8")
    for source in cast(dict[str, Any], expected["sources"]).values():
        source.update(
            username_env=SOURCE_USERNAME_REF, password_env=SOURCE_PASSWORD_REF
        )
    for scale in cast(dict[str, Any], expected["scales"]).values():
        scale["password_env"] = SCALE_PASSWORD_REF
    assert parse_settings(read_settings_export(path)) == parse_settings(expected)


@pytest.mark.parametrize("example", [True, False])
def test_toml_and_local_json_equivalence(tmp_path: Path, example: bool):
    path = Path(__file__).resolve().parents[1] / "config.example.toml"
    if not example:
        path = tmp_path / "flat.toml"
        path.write_text(
            """[source]
url = "https://example.com/shop"
username_env = "USER"
password_env = "PASS"
[profiles.retail]
entity = "Catalog_Goods"
filter = "true"
name = "Description"
plu = "PLU"
code = "Code"
price = "Price"
""",
            encoding="utf-8",
        )
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    local = json.loads(json.dumps(normalize_mappings(normalize_sources(raw))))
    assert normalize_mappings(raw) == normalize_mappings(local) == local
    assert load_settings(path) == parse_settings(local)


@pytest.mark.parametrize("value", ["stop", "assigned"])
def test_v6_roundtrip_preserves_multiple_sku_with_exchange_rule(
    tmp_path: Path, value: str
) -> None:
    exported = tmp_path / "exported-v6.json"
    reexported = tmp_path / "reexported-v6.json"
    export_settings(multiple_sku_settings_data(value), exported)

    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert PROFILE_V6_EXPORT_VERSION == 6
    assert raw["version"] == 6
    assert raw["profiles"]["retail"]["multiple_sku"] == value
    assert "multiple_sku" not in raw["profiles"]["priced"]

    imported = cast(dict[str, Any], read_settings_export(exported))
    assert imported["profiles"]["retail"]["multiple_sku"] == value
    assert "multiple_sku" not in imported["profiles"]["priced"]
    assert parse_settings(imported).profiles["retail"].multiple_sku == value

    export_settings(imported, reexported)
    assert json.loads(reexported.read_text(encoding="utf-8")) == raw


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
def test_older_exports_reject_multiple_sku_requiring_version_6(
    tmp_path: Path, version: int
) -> None:
    path = tmp_path / "old-version.json"
    if version == 1:
        data = legacy_v1_settings_data()
    elif version == 2:
        data = old_v2_settings_data()
    else:
        data = settings_data()
    data["profiles"]["retail"]["multiple_sku"] = "stop"
    path.write_text(json.dumps({"version": version, **data}), encoding="utf-8")

    with pytest.raises(ValueError, match="версии 6"):
        read_settings_export(path)


@pytest.mark.parametrize("value", ["", "zero", "STOP", True, None, 42, ["stop"]])
def test_export_and_read_reject_invalid_multiple_sku_atomically(
    tmp_path: Path, value: object
) -> None:
    data = multiple_sku_settings_data("stop")
    data["profiles"]["retail"]["multiple_sku"] = value
    export_path = tmp_path / "must-not-exist.json"

    with pytest.raises(ValueError, match="multiple_sku"):
        export_settings(data, export_path)
    assert not export_path.exists()

    read_path = tmp_path / "invalid-v6.json"
    read_path.write_text(json.dumps({"version": 6, **data}), encoding="utf-8")
    with pytest.raises(ValueError, match="multiple_sku"):
        read_settings_export(read_path)
