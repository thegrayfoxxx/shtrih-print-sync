from copy import deepcopy

import pytest

from shtrih_print_sync.domain.settings import DEFAULT_SOURCE_ID, Source
from shtrih_print_sync.domain.validation import section
from shtrih_print_sync.infrastructure.storage.config import parse_settings
from shtrih_print_sync.infrastructure.storage.decoding import load_source
from shtrih_print_sync.infrastructure.storage.migrations import normalize_sources


def source_table(name: str) -> dict[str, object]:
    return {
        "url": f"https://example.com/{name}",
        "username_env": f"{name}_user",
        "password_env": f"{name}_password",
    }


def profile_source(normalized: dict[str, object], profile_id: str) -> object:
    profiles = section(normalized["profiles"], "profiles")
    return section(profiles[profile_id], profile_id)["source"]


def profile_table(**extra: object) -> dict[str, object]:
    return {
        "entity": "Catalog_Goods",
        "filter": "IsWeighted eq true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "price": "Price",
        **extra,
    }


def test_legacy_source_maps_to_stable_default_id() -> None:
    data = {
        "source": source_table("main"),
        "profiles": {"retail": profile_table()},
        "scales": {},
    }
    original = deepcopy(data)

    normalized = normalize_sources(data)

    assert data == original
    assert normalized["sources"] == {DEFAULT_SOURCE_ID: source_table("main")}
    assert profile_source(normalized, "retail") == DEFAULT_SOURCE_ID
    assert "source" not in normalized
    parsed = parse_settings(data)
    assert parsed.sources == {DEFAULT_SOURCE_ID: load_source(source_table("main"))}
    assert parsed.source == parsed.sources[DEFAULT_SOURCE_ID]
    assert parsed.profiles["retail"].source_id == DEFAULT_SOURCE_ID


def test_canonical_multiple_sources_require_explicit_profile_bindings() -> None:
    data = {
        "sources": {
            "north": source_table("north"),
            "south": source_table("south"),
        },
        "profiles": {
            "retail": profile_table(source="south"),
            "wholesale": profile_table(source="north"),
        },
        "scales": {},
    }

    normalized = normalize_sources(data)
    assert profile_source(normalized, "retail") == "south"
    assert profile_source(normalized, "wholesale") == "north"
    parsed = parse_settings(data)
    assert list(parsed.sources) == ["north", "south"]
    assert parsed.profiles["retail"].source_id == "south"
    assert parsed.profiles["wholesale"].source_id == "north"
    with pytest.raises(ValueError, match="только при одном"):
        _ = parsed.source


def test_canonical_single_source_is_inferred_unambiguously() -> None:
    data = {
        "sources": {"main": source_table("main")},
        "profiles": {"retail": profile_table()},
        "scales": {},
    }
    normalized = normalize_sources(data)
    assert profile_source(normalized, "retail") == "main"
    assert parse_settings(data).profiles["retail"].source_id == "main"


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            {
                "source": source_table("legacy"),
                "sources": {"main": source_table("main")},
                "profiles": {},
            },
            "одновременно",
        ),
        (
            {
                "sources": {
                    "north": source_table("north"),
                    "south": source_table("south"),
                },
                "profiles": {"retail": profile_table()},
            },
            "укажите источник",
        ),
        (
            {
                "sources": {"main": source_table("main")},
                "profiles": {"retail": profile_table(source="missing")},
            },
            "не найден",
        ),
        (
            {
                "sources": {"main": source_table("main")},
                "profiles": {"retail": profile_table(source=" ")},
            },
            "укажите идентификатор",
        ),
        (
            {
                "sources": {" ": source_table("main")},
                "profiles": {},
            },
            "непустой строкой",
        ),
    ],
)
def test_normalize_sources_rejects_ambiguous_dangling_and_invalid_bindings(
    data: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        normalize_sources(data)
    with pytest.raises(ValueError, match=message):
        parse_settings(data)


def test_normalize_sources_accepts_unconfigured_empty_source() -> None:
    assert normalize_sources({"source": {}, "profiles": {}, "scales": {}}) == {
        "sources": {},
        "profiles": {},
        "scales": {},
    }
    assert normalize_sources({"sources": {}, "profiles": {}}) == {
        "sources": {},
        "profiles": {},
    }
    assert normalize_sources({}) == {"sources": {}, "profiles": {}}


def test_source_title_is_optional_and_preserved() -> None:
    table = source_table("main")
    assert load_source(table).title is None
    assert load_source({**table, "title": " Основная "}) == Source(
        "https://example.com", "main", "main_user", "main_password", title="Основная"
    )
    parsed = parse_settings(
        {
            "sources": {
                "main": {**table, "title": "Основная"},
                "other": source_table("other"),
            },
            "profiles": {"retail": profile_table(source="main")},
            "scales": {},
        }
    )
    assert parsed.sources["main"].title == "Основная"
    assert parsed.sources["other"].title is None
