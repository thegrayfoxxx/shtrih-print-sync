import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime

from shtrih_print_sync.application.preparation import prepare_profiles
from shtrih_print_sync.application.results import PreparationError
from shtrih_print_sync.domain.catalog import CatalogResult
from shtrih_print_sync.domain.settings import Profile, Settings, Source


def test_missing_profile_and_source_do_not_block_other_scales():
    profile = Profile("Goods", "", "PLU", "Code", "Name", "Price", None, None)
    source = Source("server", "publication", "username", "password")
    settings = Settings(
        {profile.source_id: source},
        {"shop": profile, "other": replace(profile, source_id="missing")},
        {},
    )
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    missing = []
    reads = []
    catalog = CatalogResult([], [])

    async def read(session, key, selected, origin, moment):
        reads.append((session, key, selected, origin, moment))
        return catalog

    results = asyncio.run(
        prepare_profiles(
            settings,
            ["unknown", "shop", "other", "shop"],
            cutoff=cutoff,
            connect=nullcontext,
            read=read,
            describe=lambda *args: "error",
            missing=missing.append,
        )
    )
    assert list(results) == ["unknown", "shop", "other"]
    assert reads == [(source, "shop", profile, source, cutoff)]
    assert results["shop"] is catalog
    assert len(missing) == 2
    assert results["unknown"] == PreparationError("prepare", "", "unknown", missing[0])
    assert results["other"] == PreparationError(
        "source", "missing", "other", missing[1]
    )
