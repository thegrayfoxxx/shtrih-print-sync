import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from shtrih_print_sync.application.drafts import (
    UNSET,
    MappingDraft,
    ProfileDraft,
    ScaleDraft,
    SourceDraft,
)
from shtrih_print_sync.infrastructure.storage.config import parse_settings
from shtrih_print_sync.infrastructure.storage.migrations import normalize_mappings
from shtrih_print_sync.infrastructure.storage.transfer import export_settings


def document() -> dict[str, Any]:
    return {
        "sources": {
            "shop": {
                "url": "https://example.com/shop",
                "username_env": "USER",
                "password_env": "PASS",
            }
        },
        "mappings": {
            "goods": {
                "source": "shop",
                "entity": "Catalog_Номенклатура",
                "plu": "PLU",
                "code": "Code",
                "name": "Name",
                "price": "Price",
            }
        },
        "profiles": {"fruit": {"source": "shop", "mapping": "goods", "filter": "true"}},
        "scales": {
            "front": {
                "name": "Прилавок",
                "host": "127.0.0.1",
                "profile": "fruit",
                "password_env": "SCALE",
            }
        },
    }


def test_draft_round_trip_and_local_extensions(tmp_path: Path):
    data = document()
    for tables in data.values():
        for table in tables.values():
            table["local_only"] = {"history": [1]}
    original = deepcopy(data)
    source = SourceDraft.from_table(data["sources"]["shop"])
    mapping = MappingDraft.from_table(data["mappings"]["goods"])
    profile = ProfileDraft.from_table(data["profiles"]["fruit"])
    scale = ScaleDraft.from_table(data["scales"]["front"])
    drafts = {
        "sources": {"shop": source},
        "mappings": {"goods": mapping},
        "profiles": {"fruit": profile},
        "scales": {"front": scale},
    }
    assert parse_settings(drafts) == parse_settings(data)
    assert mapping.description_field is UNSET
    source.title = "Магазин"
    mapping.description_field = False
    profile.include_subgroups = False
    scale.verify_messages = False
    before = deepcopy(drafts)
    normalized = normalize_mappings(drafts)
    assert normalize_mappings(normalized) == normalized
    assert drafts == before
    settings = parse_settings(drafts)
    assert settings == parse_settings(normalized)
    assert settings.source.title == "Магазин"
    assert settings.profiles["fruit"].description_field is None
    assert settings.scales["front"].verify_messages is False
    assert (
        json.loads(json.dumps(normalized))["profiles"]["fruit"]["include_subgroups"]
        is False
    )
    path = tmp_path / "export.json"
    export_settings(normalized, path)
    assert "local_only" not in path.read_text(encoding="utf-8")
    for tables in normalized.values():
        assert isinstance(tables, dict)
        for table in tables.values():
            assert table["local_only"] == {"history": [1]}
            table["local_only"]["history"].append(2)
    assert drafts == before
    assert data == original


def test_unset_false_empty_and_invalid_are_distinct():
    data = document()
    draft = MappingDraft.from_table(data["mappings"]["goods"])
    data["mappings"]["goods"] = draft
    draft.description_field = ""
    with pytest.raises(ValueError, match="description_field"):
        parse_settings(data)
    assert draft.to_table()["description_field"] == ""
    draft.description_field = False
    assert parse_settings(data).profiles["fruit"].description_field is None
    draft.description_field = UNSET
    assert "description_field" not in draft.to_table()
    assert parse_settings(data).profiles["fruit"].description_field == "Комментарий"
    data["profiles"]["fruit"] = ProfileDraft(
        mapping="goods", filter="true", selected_products=[]
    )
    with pytest.raises(ValueError, match="хотя бы один товар"):
        parse_settings(data)


@pytest.mark.parametrize("value", [0, 1, None, "false", ""])
@pytest.mark.parametrize(
    "path",
    [
        "profiles.fruit.allow_zero_price",
        "profiles.fruit.upload_zero_price",
        "profiles.fruit.include_subgroups",
        "scales.front.enabled",
        "scales.front.batch_upload",
        "scales.front.fast_load",
        "scales.front.lookup_new_plu_only",
        "scales.front.upload_descriptions",
        "scales.front.upload_shelf_life",
        "scales.front.verify_item_code",
        "scales.front.verify_plu",
        "scales.front.verify_messages",
    ],
)
def test_flag_error_identifies_exact_field(path: str, value: object):
    data = document()
    section, name, key = path.split(".")
    data[section][name][key] = value
    before = deepcopy(data)
    with pytest.raises(ValueError) as error:
        parse_settings(data)
    assert path in str(error.value)
    assert data == before


def test_disabled_scale_keeps_diagnostic():
    data = document()
    data["scales"]["front"].update(enabled=False, verify_messages=0)
    settings = parse_settings(data)
    assert not settings.scales
    assert "scales.front.verify_messages" in settings.disabled_scale_errors["front"]


def test_flat_drafts_normalize_to_stable_mapping_id():
    data = document()
    data["source"] = SourceDraft.from_table(data.pop("sources")["shop"])
    flat = data.pop("mappings")["goods"]
    flat.pop("source")
    data["profiles"] = {" fruit ": ProfileDraft.from_table({**flat, "filter": "true"})}
    data["scales"] = {}
    normalized = normalize_mappings(data)
    assert normalize_mappings(normalized) == normalized
    assert parse_settings(data).profiles[" fruit "].mapping_id == "fruit"
