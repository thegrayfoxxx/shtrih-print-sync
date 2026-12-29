import json
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path

import pytest

from shtrih_print_sync.domain.settings import (
    DEFAULT_SOURCE_ID,
    MAPPING_TECHNICAL_FIELDS,
    MissingPrice,
    MissingSku,
)
from shtrih_print_sync.domain.validation import section
from shtrih_print_sync.infrastructure.storage.config import parse_settings
from shtrih_print_sync.infrastructure.storage.decoding import load_profile
from shtrih_print_sync.infrastructure.storage.files import write_json
from shtrih_print_sync.infrastructure.storage.migrations import (
    bind_profile,
    normalize_mappings,
    resolve_profile,
)

RULE_ID = "11111111-1111-1111-1111-111111111111"
PRODUCT_ID = "22222222-2222-2222-2222-222222222222"
PRICE_TECHNICAL = {
    "entity": "InformationRegister_Prices",
    "product_key": "Номенклатура_Key",
    "value": "Цена",
    "period": "Период",
}
EMPTY_CANONICAL = {"sources": {}, "profiles": {}, "scales": {}}
EMPTY_NORMALIZED = {"sources": {}, "profiles": {}, "mappings": {}, "scales": {}}
EMPTY_LEGACY = {"source": {}, "profiles": {}, "scales": {}}


def source_table(name: str) -> dict[str, object]:
    return {
        "url": f"https://example.com/{name}",
        "username_env": f"{name}_user",
        "password_env": f"{name}_password",
    }


def settings(
    profiles: Mapping[str, object],
    *,
    sources: Mapping[str, object] | None = None,
    **extra: object,
) -> dict[str, object]:
    return {
        "sources": {"main": source_table("main")} if sources is None else sources,
        "profiles": profiles,
        "scales": {},
        **extra,
    }


def scale(profile: str = "retail") -> dict[str, object]:
    return {
        "name": "Front",
        "host": "127.0.0.1",
        "port": 1111,
        "password_env": "front_password",
        "profile": profile,
    }


def catalog_profile(**extra: object) -> dict[str, object]:
    return {
        "entity": "Catalog_Goods",
        "filter": "IsWeighted eq true",
        "name": "Description",
        **extra,
    }


def inline_profile(**extra: object) -> dict[str, object]:
    return {
        **catalog_profile(plu="PLU", code="Code", price="Price"),
        **extra,
    }


def priced_profile(**extra: object) -> dict[str, object]:
    return catalog_profile(source="main", price="Price", **extra)


def business_prices(**extra: object) -> dict[str, object]:
    return {
        "filter": "Активность eq true",
        "missing_kg_price": "skip",
        "wrong_unit_price": "skip",
        "local_price_option": {"mode": "legacy"},
        **extra,
    }


def external_prices(**extra: object) -> dict[str, object]:
    return {**PRICE_TECHNICAL, **business_prices(**extra)}


def external_profile(
    *, prices: dict[str, object] | None = None, **extra: object
) -> dict[str, object]:
    return catalog_profile(
        plu="PLU",
        code="Code",
        product_key="Ref_Key",
        prices=external_prices() if prices is None else prices,
        **extra,
    )


def mapping_table(
    *, source: str = "main", title: str = "", price: str = "Price"
) -> dict[str, object]:
    mapping = inline_profile(source=source, title=title, price=price)
    del mapping["filter"]
    return mapping


def mapping_entry(normalized: dict[str, object], mapping_id: str) -> dict[str, object]:
    mappings = section(normalized["mappings"], "mappings")
    return section(mappings[mapping_id], mapping_id)


def profile_entry(normalized: dict[str, object], profile_id: str) -> dict[str, object]:
    profiles = section(normalized["profiles"], "profiles")
    return section(profiles[profile_id], profile_id)


def test_normalize_mappings_migrates_legacy_profiles_with_stable_shared_ids() -> None:
    data = {
        "source": source_table("main"),
        "profiles": {
            "retail_b": inline_profile(
                title="Прилавок",
                selected_products=[PRODUCT_ID],
                upload_zero_price=True,
                missing_price="skip",
                price_kind_title="Розничная цена",
                unknown_local={"owner": "shop"},
            ),
            "retail_a": inline_profile(
                title="Копия",
                filter="IsFolder eq false",
                long_names="shorten",
                selected_products=[PRODUCT_ID],
            ),
            "other": inline_profile(title="Другой", price="OtherPrice"),
        },
        "scales": {},
    }
    original = deepcopy(data)

    normalized = normalize_mappings(data)

    assert data == original
    assert normalized["sources"] == {DEFAULT_SOURCE_ID: source_table("main")}
    mappings = section(normalized["mappings"], "mappings")
    assert set(mappings) == {"other", "retail_a"}
    assert mapping_entry(normalized, "retail_a") == mapping_table(
        source=DEFAULT_SOURCE_ID, title="Копия"
    )
    assert mapping_entry(normalized, "other") == mapping_table(
        source=DEFAULT_SOURCE_ID, title="Другой", price="OtherPrice"
    )

    assert profile_entry(normalized, "retail_a") == {
        "source": DEFAULT_SOURCE_ID,
        "mapping": "retail_a",
        "filter": "IsFolder eq false",
        "title": "Копия",
        "long_names": "shorten",
        "selected_products": [PRODUCT_ID],
    }
    retail_b = profile_entry(normalized, "retail_b")
    assert retail_b["mapping"] == "retail_a"
    assert retail_b["title"] == "Прилавок"
    assert retail_b["price_kind_title"] == "Розничная цена"
    assert retail_b["unknown_local"] == {"owner": "shop"}
    assert "unknown_local" not in mapping_entry(normalized, "retail_a")
    assert "price_kind_title" not in mapping_entry(normalized, "retail_a")
    assert normalize_mappings(normalized) == normalized

    parsed = parse_settings(data)
    assert parsed.profiles["retail_a"].mapping_id == "retail_a"
    assert parsed.profiles["retail_b"].mapping_id == "retail_a"
    assert parsed.profiles["retail_b"].price_kind_title == "Розничная цена"
    assert parsed.profiles["retail_b"].missing_price is MissingPrice.SKIP
    assert parsed.profiles["other"].mapping_id == "other"


def test_normalize_mappings_scopes_identical_technical_by_source() -> None:
    north_a_business = business_prices(
        filter="A eq true",
        wrong_unit_price="stop",
        local_price_option={"a": 1},
    )
    north_b_business = business_prices(filter="B eq true")
    data = settings(
        {
            "north_a": external_profile(
                source="north",
                title="Север A",
                prices={**PRICE_TECHNICAL, **north_a_business},
            ),
            "north_b": external_profile(
                source="north",
                title="Север B",
                prices={**PRICE_TECHNICAL, **north_b_business},
            ),
            "north_other_period": external_profile(
                source="north",
                title="Север период",
                prices=external_prices(period="Период_2", filter="Период eq 2"),
            ),
            "south_a": external_profile(source="south", title="Юг"),
        },
        sources={"north": source_table("north"), "south": source_table("south")},
    )
    original = deepcopy(data)

    normalized = normalize_mappings(data)

    assert data == original
    mappings = section(normalized["mappings"], "mappings")
    assert set(mappings) == {"north_a", "north_other_period", "south_a"}
    assert mapping_entry(normalized, "north_a")["source"] == "north"
    assert mapping_entry(normalized, "north_a")["prices"] == PRICE_TECHNICAL
    assert mapping_entry(normalized, "north_other_period")["prices"] == {
        **PRICE_TECHNICAL,
        "period": "Период_2",
    }
    assert mapping_entry(normalized, "south_a")["source"] == "south"
    assert profile_entry(normalized, "north_b")["mapping"] == "north_a"
    assert profile_entry(normalized, "north_a")["prices"] == north_a_business
    assert profile_entry(normalized, "north_b")["prices"] == north_b_business

    north_a_profile = profile_entry(normalized, "north_a")
    resolved = resolve_profile(north_a_profile, mappings)
    assert resolved["mapping"] == "north_a"
    assert resolved["source"] == "north"
    assert resolved["prices"] == {**north_a_business, **PRICE_TECHNICAL}
    loaded = load_profile(resolved)
    assert loaded.mapping_id == "north_a"
    assert loaded.source_id == "north"
    assert loaded.prices is not None
    assert loaded.prices.period == "Период"
    assert loaded.prices.filter == "A eq true"
    assert loaded.prices.skip_wrong_unit is False
    assert loaded.missing_price is MissingPrice.SKIP

    parsed = parse_settings(data)
    parsed_north_a = parsed.profiles["north_a"]
    parsed_north_other = parsed.profiles["north_other_period"]
    assert parsed_north_a.mapping_id == "north_a"
    assert parsed_north_a.prices is not None
    assert parsed_north_a.prices.period == "Период"
    assert parsed_north_a.prices.skip_wrong_unit is False
    assert parsed_north_other.mapping_id == "north_other_period"
    assert parsed_north_other.prices is not None
    assert parsed_north_other.prices.period == "Период_2"
    assert parsed.profiles["south_a"].mapping_id == "south_a"
    assert parsed.profiles["south_a"].source_id == "south"


def test_normalize_mappings_keeps_existing_mapping_names_and_avoids_collisions() -> (
    None
):
    data = settings(
        {
            "alpha": inline_profile(source="main", title="Новый A", price="PriceA"),
            "beta": inline_profile(source="main", title="Новый B", price="PriceB"),
        },
        mappings={"alpha": mapping_table(title="Старый", price="OldPrice")},
    )

    normalized = normalize_mappings(data)

    mappings = section(normalized["mappings"], "mappings")
    assert set(mappings) == {"alpha", "alpha_2", "beta"}
    assert mapping_entry(normalized, "alpha") == mapping_table(
        title="Старый", price="OldPrice"
    )
    assert mapping_entry(normalized, "alpha_2") == mapping_table(
        title="Новый A", price="PriceA"
    )
    assert mapping_entry(normalized, "beta") == mapping_table(
        title="Новый B", price="PriceB"
    )
    assert profile_entry(normalized, "alpha")["mapping"] == "alpha_2"
    assert profile_entry(normalized, "beta")["mapping"] == "beta"
    assert normalize_mappings(normalized) == normalized

    parsed = parse_settings(data)
    assert parsed.profiles["alpha"].mapping_id == "alpha_2"
    assert parsed.profiles["alpha"].price == "PriceA"
    assert parsed.profiles["beta"].mapping_id == "beta"


def test_bind_profile_strips_only_technical_fields_and_preserves_local_settings() -> (
    None
):
    draft = inline_profile(
        source="main",
        mapping="old",
        product_key="Ref_Key",
        code_source="unf_sku",
        exchange_rule=RULE_ID,
        title="Розница",
        long_names="shorten",
        selected_products=[PRODUCT_ID],
        upload_zero_price=True,
        missing_price="skip",
        price_kind_title="Розничная цена",
        unknown_local={"flag": True},
        prices={
            **PRICE_TECHNICAL,
            "filter": "Активность eq true",
            "missing_kg_price": "skip",
            "wrong_unit_price": "skip",
            "local_price_flag": 7,
        },
    )
    original = deepcopy(draft)

    profile = bind_profile(draft, " map-1 ")

    assert draft == original
    assert profile == {
        "source": "main",
        "mapping": "map-1",
        "filter": "IsWeighted eq true",
        "title": "Розница",
        "long_names": "shorten",
        "selected_products": [PRODUCT_ID],
        "upload_zero_price": True,
        "missing_price": "skip",
        "price_kind_title": "Розничная цена",
        "unknown_local": {"flag": True},
        "prices": {
            "filter": "Активность eq true",
            "missing_kg_price": "skip",
            "wrong_unit_price": "skip",
            "local_price_flag": 7,
        },
    }
    assert not any(field in profile for field in MAPPING_TECHNICAL_FIELDS)
    nested = section(profile["prices"], "prices")
    assert not any(field in nested for field in PRICE_TECHNICAL)
    with pytest.raises(ValueError, match="идентификатор сопоставления"):
        bind_profile(draft, "   ")
    with pytest.raises(ValueError, match="prices"):
        bind_profile({**draft, "prices": []}, "map-1")


def test_resolve_profile_keeps_legacy_inline_profiles_and_reports_bad_links() -> None:
    legacy = inline_profile(title="Старый")
    assert resolve_profile(legacy, {}) == legacy
    assert load_profile(resolve_profile(legacy, {})).title == "Старый"

    mapping = mapping_table()
    bad_links: list[tuple[dict[str, object], dict[str, object], str]] = [
        (
            {"source": "main", "mapping": "missing", "filter": "true"},
            {"present": mapping},
            "не найдено",
        ),
        (
            {"source": "other", "mapping": "present", "filter": "true"},
            {"present": mapping},
            "другому источнику",
        ),
        (
            {"source": "main", "mapping": "present", "filter": "true"},
            {"present": mapping, "unused": deepcopy(mapping)},
            "Неоднозначные",
        ),
        (
            {"source": "main", "mapping": "present", "filter": "true"},
            {"present": mapping, "unused": {"source": "main", "title": ""}},
            "Сопоставление «unused»",
        ),
        (
            {"source": "main", "mapping": "present", "filter": "true"},
            {"present": {**mapping, "title": 5}},
            "title",
        ),
    ]
    for profile, mappings, message in bad_links:
        with pytest.raises(ValueError, match=message):
            resolve_profile(profile, mappings)


def test_parse_settings_applies_price_policies_and_price_kind_title() -> None:
    data = settings(
        {
            "legacy_zero": external_profile(
                source="main",
                upload_zero_price=True,
                price_kind_title="  Старая розница  ",
                prices=external_prices(wrong_unit_price="stop"),
            ),
            "legacy_skip": external_profile(source="main"),
            "canonical": external_profile(source="main", missing_price="skip"),
        }
    )

    parsed = parse_settings(data)

    legacy_zero = parsed.profiles["legacy_zero"]
    assert legacy_zero.missing_price is MissingPrice.ZERO
    assert legacy_zero.price_kind_title == "Старая розница"
    assert legacy_zero.prices is not None
    assert legacy_zero.prices.skip_wrong_unit is False
    assert legacy_zero.prices.period == "Период"
    legacy_skip = parsed.profiles["legacy_skip"]
    assert legacy_skip.missing_price is MissingPrice.SKIP
    assert legacy_skip.price_kind_title is None
    assert legacy_skip.prices is not None
    assert legacy_skip.prices.skip_wrong_unit is True
    canonical = parsed.profiles["canonical"]
    assert canonical.missing_price is MissingPrice.SKIP
    assert canonical.prices is not None
    assert canonical.prices.skip_wrong_unit is True
    assert (
        legacy_zero.mapping_id
        == legacy_skip.mapping_id
        == canonical.mapping_id
        == "canonical"
    )

    normalized = normalize_mappings(data)
    canonical_profile = profile_entry(normalized, "canonical")
    assert canonical_profile["missing_price"] == "skip"
    assert canonical_profile["prices"] == business_prices()


def test_load_profile_and_parse_settings_reject_malformed_price_kind_title() -> None:
    assert load_profile(inline_profile()).price_kind_title is None
    assert (
        load_profile(inline_profile(price_kind_title="  Оптовая  ")).price_kind_title
        == "Оптовая"
    )
    for bad in (123, "", "   "):
        profile = inline_profile(price_kind_title=bad)
        with pytest.raises(ValueError, match="price_kind_title"):
            load_profile(profile)
        with pytest.raises(ValueError, match="price_kind_title"):
            parse_settings(settings({"retail": {**profile, "source": "main"}}))


@pytest.mark.parametrize(
    ("profile", "prices", "message"),
    [
        (
            {"upload_zero_price": "true"},
            {},
            "upload_zero_price.*true или false",
        ),
        ({"missing_price": "bad"}, {}, "missing_price"),
        ({}, {"missing_kg_price": "stop"}, "missing_kg_price"),
        ({}, {"wrong_unit_price": "zero"}, "wrong_unit_price"),
    ],
)
def test_parse_settings_rejects_malformed_price_policies(
    profile: dict[str, object],
    prices: dict[str, object],
    message: str,
) -> None:
    table = external_profile(source="main", prices=external_prices(**prices), **profile)
    with pytest.raises(ValueError, match=message):
        parse_settings(settings({"retail": table}))


def test_parse_settings_resolves_exchange_rule_and_sku_dependencies() -> None:
    exchange = catalog_profile(
        source="main",
        product_key="Ref_Key",
        exchange_rule=RULE_ID.upper(),
        price_kind_title="Обмен УНФ",
        prices=external_prices(),
    )
    sku = catalog_profile(
        source="main",
        price="Price",
        product_key="Ref_Key",
        code_source="unf_sku",
        long_names="shorten",
        selected_products=[PRODUCT_ID],
        upload_zero_price=True,
        price_kind_title="Цена SKU",
    )
    parsed = parse_settings(settings({"exchange": exchange, "sku": sku}))

    exchange_profile = parsed.profiles["exchange"]
    assert exchange_profile.mapping_id == "exchange"
    assert exchange_profile.exchange_rule == RULE_ID
    assert exchange_profile.product_key == "Ref_Key"
    assert exchange_profile.plu is None
    assert exchange_profile.code is None
    assert exchange_profile.price_kind_title == "Обмен УНФ"
    assert exchange_profile.prices is not None
    assert exchange_profile.prices.period == "Период"

    sku_profile = parsed.profiles["sku"]
    assert sku_profile.mapping_id == "sku"
    assert sku_profile.sku_as_plu is True
    assert sku_profile.product_key == "Ref_Key"
    assert sku_profile.plu is None
    assert sku_profile.code is None
    assert sku_profile.price == "Price"
    assert sku_profile.shorten_names is True
    assert sku_profile.selected_products == (PRODUCT_ID,)
    assert sku_profile.missing_price is MissingPrice.ZERO
    assert sku_profile.price_kind_title == "Цена SKU"


@pytest.mark.parametrize(
    ("profile", "message"),
    [
        (
            inline_profile(source="main", product_key="Ref_Key", exchange_rule=RULE_ID),
            "Выберите поля карточки",
        ),
        (priced_profile(exchange_rule=RULE_ID), "product_key"),
        (
            priced_profile(product_key="Ref_Key", exchange_rule="not-a-uuid"),
            "UUID",
        ),
        (
            inline_profile(source="main", product_key="Ref_Key", code_source="bad"),
            "code_source",
        ),
        (
            priced_profile(
                product_key="Ref_Key",
                code_source="unf_sku",
                exchange_rule=RULE_ID,
            ),
            "один источник ПЛУ",
        ),
    ],
)
def test_parse_settings_rejects_invalid_exchange_rule_dependencies(
    profile: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_settings(settings({"retail": profile}))


def test_fully_empty_canonical_state_parses_and_saves(tmp_path: Path) -> None:
    data = EMPTY_CANONICAL

    normalized = normalize_mappings(data)
    assert normalized == EMPTY_NORMALIZED
    parsed = parse_settings(data)
    assert parsed.sources == {}
    assert parsed.profiles == {}
    assert parsed.scales == {}

    path = tmp_path / "settings.json"
    write_json(path, normalized)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == normalized
    assert parse_settings(saved).sources == {}


def test_empty_legacy_root_without_dependencies_is_accepted() -> None:
    data = EMPTY_LEGACY

    normalized = normalize_mappings(data)
    assert normalized == EMPTY_NORMALIZED
    assert parse_settings(data).sources == {}

    with pytest.raises(ValueError, match="укажите источник"):
        parse_settings(
            {"source": {}, "profiles": {"retail": inline_profile()}, "scales": {}}
        )
    with pytest.raises(ValueError, match="профиль «retail» не найден"):
        parse_settings({"source": {}, "profiles": {}, "scales": {"front": scale()}})


def test_fresh_local_settings_open_and_save_accept_legacy_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shtrih_print_sync.infrastructure.storage import local

    class Vault:
        pass

    monkeypatch.setattr(local, "WinVaultKeyring", Vault)
    storage = local.LocalSettings(tmp_path)
    fresh = storage.read()
    assert fresh == EMPTY_LEGACY
    assert parse_settings(fresh).sources == {}

    storage.save(fresh, {})
    assert storage.read() == fresh
    assert parse_settings(storage.read()).sources == {}


@pytest.mark.parametrize(
    "technical",
    [
        {"price": "OtherPrice"},
        {"price": "Price"},
        {"prices": {"period": "Период"}},
    ],
)
def test_normalize_mappings_rejects_technical_payload_with_explicit_mapping(
    technical: dict[str, object],
) -> None:
    mapping = mapping_table(title="Основное")
    profile = {
        "source": "main",
        "mapping": "retail_mapping",
        "filter": "IsWeighted eq true",
        "title": "Розница",
        **technical,
    }
    data = settings({"retail": profile}, mappings={"retail_mapping": mapping})

    with pytest.raises(ValueError, match="технические поля"):
        normalize_mappings(data)
    with pytest.raises(ValueError, match="технические поля"):
        parse_settings(data)
    with pytest.raises(ValueError, match="технические поля"):
        resolve_profile(profile, {"retail_mapping": mapping})

    bound = bind_profile(profile, "retail_mapping")
    parsed = parse_settings(
        settings({"retail": bound}, mappings={"retail_mapping": mapping})
    )
    assert parsed.profiles["retail"].mapping_id == "retail_mapping"
    assert parsed.profiles["retail"].title == "Розница"


def test_empty_sources_still_reject_dangling_profiles_and_scales() -> None:
    with pytest.raises(ValueError, match="не найден"):
        parse_settings(settings({"retail": inline_profile(source="missing")}))
    with pytest.raises(ValueError, match="профиль «retail» не найден"):
        parse_settings(settings({}, scales={"front": scale()}))
    with pytest.raises(ValueError, match="mappings"):
        parse_settings(settings({}, mappings=[]))


def test_missing_sku_defaults_to_stop_and_accepts_skip() -> None:
    assert load_profile(inline_profile()).missing_sku is MissingSku.STOP
    assert (
        load_profile(inline_profile(missing_sku=" stop ")).missing_sku
        is MissingSku.STOP
    )
    assert (
        load_profile(inline_profile(missing_sku="skip")).missing_sku is MissingSku.SKIP
    )
    data = settings({"retail": inline_profile(source="main", missing_sku="skip")})

    parsed = parse_settings(data)

    assert parsed.profiles["retail"].missing_sku is MissingSku.SKIP
    normalized = normalize_mappings(data)
    assert profile_entry(normalized, "retail")["missing_sku"] == "skip"
    assert "missing_sku" not in mapping_entry(normalized, "retail")


@pytest.mark.parametrize("value", ["zero", "", "   ", True, 1, None])
def test_missing_sku_rejects_unknown_values(value: object) -> None:
    with pytest.raises(ValueError, match="missing_sku"):
        load_profile(inline_profile(missing_sku=value))


def test_explicit_description_and_shelf_life_fields_move_to_mapping() -> None:
    draft = inline_profile(
        source="main",
        title="Витрина",
        description_field="ОписаниеДляЭтикетки",
        shelf_life_field="СрокХранения",
        shelf_life_unit="months",
        missing_sku="skip",
    )
    data = settings({"retail": draft})

    normalized = normalize_mappings(data)

    mapping = mapping_entry(normalized, "retail")
    profile = profile_entry(normalized, "retail")
    assert mapping["description_field"] == "ОписаниеДляЭтикетки"
    assert mapping["shelf_life_field"] == "СрокХранения"
    assert mapping["shelf_life_unit"] == "months"
    assert "shelf_life_unit_field" not in mapping
    for field in (
        "description_field",
        "shelf_life_field",
        "shelf_life_unit_field",
        "shelf_life_unit",
    ):
        assert field not in profile
    assert profile["missing_sku"] == "skip"

    resolved = resolve_profile(profile, section(normalized["mappings"], "mappings"))
    loaded = load_profile(resolved)
    assert loaded.description_field == "ОписаниеДляЭтикетки"
    assert loaded.description_field_required is True
    assert loaded.shelf_life_field == "СрокХранения"
    assert loaded.shelf_life_field_required is True
    assert loaded.shelf_life_unit_field is None
    assert loaded.shelf_life_unit == "months"
    assert loaded.missing_sku is MissingSku.SKIP


def test_legacy_unf_profile_resolves_optional_unf_defaults() -> None:
    legacy = load_profile(
        inline_profile(
            entity="Catalog_Номенклатура",
            source="main",
            filter="IsWeighted eq true",
        )
    )

    assert legacy.description_field == "Комментарий"
    assert legacy.description_field_required is False
    assert legacy.shelf_life_field == "СрокГодности"
    assert legacy.shelf_life_unit_field == "ЕдиницаИзмеренияСрокаГодности"
    assert legacy.shelf_life_unit is None
    assert legacy.shelf_life_field_required is False
    assert legacy.missing_sku is MissingSku.STOP

    parsed = parse_settings(
        settings(
            {
                "retail": inline_profile(
                    entity="Catalog_Номенклатура",
                    source="main",
                )
            }
        )
    )
    profile = parsed.profiles["retail"]
    assert profile.description_field == "Комментарий"
    assert profile.shelf_life_field == "СрокГодности"
    assert profile.shelf_life_unit_field == "ЕдиницаИзмеренияСрокаГодности"
    assert profile.description_field_required is False
    assert profile.shelf_life_field_required is False


def test_non_unf_profile_without_explicit_fields_does_not_read_them() -> None:
    profile = load_profile(inline_profile(source="main"))

    assert profile.description_field is None
    assert profile.description_field_required is False
    assert profile.shelf_life_field is None
    assert profile.shelf_life_unit_field is None
    assert profile.shelf_life_unit is None
    assert profile.shelf_life_field_required is False


def test_explicit_unf_names_stay_required_and_false_disables_reading() -> None:
    explicit = load_profile(
        inline_profile(
            entity="Catalog_Номенклатура",
            source="main",
            description_field="Комментарий",
            shelf_life_field="СрокГодности",
            shelf_life_unit_field="ЕдиницаИзмеренияСрокаГодности",
        )
    )
    assert explicit.description_field == "Комментарий"
    assert explicit.description_field_required is True
    assert explicit.shelf_life_field == "СрокГодности"
    assert explicit.shelf_life_unit_field == "ЕдиницаИзмеренияСрокаГодности"
    assert explicit.shelf_life_field_required is True

    disabled = load_profile(
        inline_profile(
            entity="Catalog_Номенклатура",
            source="main",
            description_field=False,
            shelf_life_field=False,
        )
    )
    assert disabled.description_field is None
    assert disabled.description_field_required is False
    assert disabled.shelf_life_field is None
    assert disabled.shelf_life_unit_field is None
    assert disabled.shelf_life_unit is None
    assert disabled.shelf_life_field_required is False


@pytest.mark.parametrize(
    ("options", "unit_field", "unit"),
    [
        ({"shelf_life_unit_field": "  ЕдиницаСрока  "}, "ЕдиницаСрока", None),
        ({"shelf_life_unit": "days"}, None, "days"),
        ({"shelf_life_unit": " months "}, None, "months"),
    ],
)
def test_custom_shelf_life_field_accepts_exactly_one_unit_source(
    options: dict[str, object], unit_field: str | None, unit: str | None
) -> None:
    profile = load_profile(
        inline_profile(source="main", shelf_life_field="СрокХранения", **options)
    )

    assert profile.shelf_life_field == "СрокХранения"
    assert profile.shelf_life_field_required is True
    assert profile.shelf_life_unit_field == unit_field
    assert profile.shelf_life_unit == unit


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"shelf_life_field": "СрокХранения"}, "ровно одну"),
        (
            {
                "shelf_life_field": "СрокХранения",
                "shelf_life_unit_field": "Единица",
                "shelf_life_unit": "days",
            },
            "ровно одну",
        ),
        ({"shelf_life_field": False, "shelf_life_unit": "days"}, "только вместе"),
        (
            {"shelf_life_field": False, "shelf_life_unit_field": "Единица"},
            "только вместе",
        ),
        ({"shelf_life_unit": "days"}, "только вместе"),
        ({"shelf_life_unit_field": "Единица"}, "только вместе"),
        ({"shelf_life_field": "Срок", "shelf_life_unit": "weeks"}, "days и months"),
        (
            {"shelf_life_field": "Срок", "shelf_life_unit_field": False},
            "shelf_life_unit_field",
        ),
        ({"description_field": True}, "description_field"),
        ({"description_field": ""}, "description_field"),
        ({"description_field": "не поле!"}, "description_field"),
        ({"shelf_life_field": True}, "shelf_life_field"),
        ({"shelf_life_field": 5}, "shelf_life_field"),
        (
            {"shelf_life_field": "Срок", "shelf_life_unit_field": " "},
            "shelf_life_unit_field",
        ),
    ],
)
def test_invalid_description_and_shelf_life_settings_are_rejected(
    extra: dict[str, object], message: str
) -> None:
    profile = inline_profile(source="main", **extra)
    with pytest.raises(ValueError, match=message):
        load_profile(profile)
    with pytest.raises(ValueError, match=message):
        parse_settings(settings({"retail": profile}))


def test_new_mapping_fields_are_source_scoped_and_keep_explicit_choices() -> None:
    data = settings(
        {
            "inherited": external_profile(source="main", entity="Catalog_Номенклатура"),
            "disabled": external_profile(
                source="main",
                entity="Catalog_Номенклатура",
                description_field=False,
            ),
            "explicit": external_profile(
                source="main",
                entity="Catalog_Номенклатура",
                description_field="Комментарий",
            ),
            "custom": external_profile(
                source="main",
                entity="Catalog_Номенклатура",
                shelf_life_field="СрокХранения",
                shelf_life_unit="days",
            ),
        }
    )

    normalized = normalize_mappings(data)

    mappings = section(normalized["mappings"], "mappings")
    assert set(mappings) == {"custom", "disabled", "explicit", "inherited"}
    assert "description_field" not in section(mappings["inherited"], "inherited")
    assert section(mappings["disabled"], "disabled")["description_field"] is False
    assert (
        section(mappings["explicit"], "explicit")["description_field"] == "Комментарий"
    )
    custom = section(mappings["custom"], "custom")
    assert custom["shelf_life_field"] == "СрокХранения"
    assert custom["shelf_life_unit"] == "days"
    for profile_id in ("custom", "disabled", "explicit", "inherited"):
        profile = profile_entry(normalized, profile_id)
        assert profile["mapping"] == profile_id
        assert not any(
            field in profile
            for field in (
                "description_field",
                "shelf_life_field",
                "shelf_life_unit_field",
                "shelf_life_unit",
            )
        )
    assert normalize_mappings(normalized) == normalized

    parsed = parse_settings(data)
    assert parsed.profiles["inherited"].description_field == "Комментарий"
    assert parsed.profiles["inherited"].description_field_required is False
    assert parsed.profiles["inherited"].shelf_life_field == "СрокГодности"
    assert parsed.profiles["disabled"].description_field is None
    assert parsed.profiles["disabled"].shelf_life_field == "СрокГодности"
    assert parsed.profiles["explicit"].description_field == "Комментарий"
    assert parsed.profiles["explicit"].description_field_required is True
    assert parsed.profiles["custom"].shelf_life_field_required is True
    assert parsed.profiles["custom"].shelf_life_unit == "days"


def test_bind_profile_strips_new_mapping_fields_but_keeps_missing_sku() -> None:
    draft = inline_profile(
        source="main",
        description_field=False,
        shelf_life_field="СрокХранения",
        shelf_life_unit="days",
        missing_sku="skip",
    )

    profile = bind_profile(draft, "map-1")

    for field in (
        "description_field",
        "shelf_life_field",
        "shelf_life_unit_field",
        "shelf_life_unit",
    ):
        assert field not in profile
        assert field in MAPPING_TECHNICAL_FIELDS
    assert profile["missing_sku"] == "skip"


def test_mapping_rejects_invalid_shelf_life_dependency_from_canonical_data() -> None:
    data = settings(
        {"retail": inline_profile(source="main", shelf_life_field="СрокХранения")}
    )
    with pytest.raises(ValueError, match="Сопоставление «retail».*ровно одну"):
        parse_settings(data)
