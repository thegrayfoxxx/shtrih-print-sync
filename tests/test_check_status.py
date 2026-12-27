from copy import deepcopy

import pytest

from shtrih_print_sync.application.check_status import current_checks


def snapshot():
    return {
        "sources": {i: {"url": i} for i in "ab"},
        "mappings": {i: {"source": i} for i in "ab"},
        "profiles": {i: {"source": i, "mapping": i} for i in "ab"},
        "scales": {i: {"profile": i} for i in "ab"},
        "scale_groups": {"a": {"scales": ["a"]}},
    }


@pytest.mark.parametrize(
    "section, change, stale",
    [
        ("sources", {"title": "Новое"}, set()),
        ("sources", {"url": "new"}, {"source", "mapping_sample", "profile", "label"}),
        ("mappings", {"sku": "new"}, {"mapping_sample", "profile", "label"}),
        ("profiles", {"filter": "new"}, {"profile", "label"}),
        ("scales", {"profile": "b"}, {"label"}),
        ("scales", {"host": "new"}, {"scale", "label"}),
        ("scales", {"name": "Новое"}, set()),
        ("scale_groups", {"scales": ["b"]}, set()),
        ("scales", None, {"scale", "label"}),
        ("mappings", None, {"mapping_sample", "profile", "label"}),
    ],
)
def test_current_checks(section, change, stale):
    old = snapshot()
    new = deepcopy(old)
    if change is None:
        del new[section]["a"]
    else:
        new[section]["a"].update(change)
    current = current_checks(old, new)
    assert {kind for kind, keys in current.items() if "a" not in keys} == stale
    assert all("b" in keys for keys in current.values())
