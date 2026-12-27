from copy import deepcopy

import pytest

from shtrih_print_sync.application.check_status import (
    ScaleMapCheckStatus,
    current_checks,
)
from shtrih_print_sync.application.settings_service import SettingsService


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
        ("mappings", {"title": "Новое"}, {"mapping_sample", "profile", "label"}),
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


def test_failed_save_keeps_snapshot_and_checks_until_retry():
    class Store:
        fail = False

        def read(self):
            return self.saved

        def save(self, data, pending, *, reviewed_disabled):
            if self.fail:
                raise OSError("disk full")
            self.saved = deepcopy(data)

    store = Store()
    service = SettingsService(store)
    service.save(**snapshot())
    service.checked_profiles.update("ab")
    service.checked_labels.update("ab")
    service.checked_scales.update("ab")
    mark = (ScaleMapCheckStatus.PASSED, "12:00", "OK")
    service.check_marks["label", "a"] = mark
    ref = service.secret_ref("password", None)
    mappings = deepcopy(service.mappings)
    mappings["a"]["sku"] = "new"
    store.fail = True
    with pytest.raises(OSError):
        service.save(mappings=mappings)
    assert service.mappings == snapshot()["mappings"]
    assert service.pending == {ref: "password"}
    assert service.check_marks["label", "a"] == mark
    assert service.checked_labels == service.checked_profiles == set("ab")
    store.fail = False
    service.save(mappings=mappings)
    assert service.pending == {}
    assert service.checked_labels == service.checked_profiles == {"b"}
    assert service.checked_scales == set("ab")
    assert service.check_marks["label", "a"][:2] == (ScaleMapCheckStatus.STALE, "12:00")
    assert store.read()["mappings"] == service.mappings == mappings
