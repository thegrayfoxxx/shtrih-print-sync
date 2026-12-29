import pytest

from shtrih_print_sync.application.settings_service import SettingsService
from shtrih_print_sync.application.transfer import ImportReview
from shtrih_print_sync.infrastructure.storage.local import LocalSettings


@pytest.mark.parametrize("password", ["", "１２", "12345", "1234"])
def test_review_failure_restores_pending_and_keeps_review_reusable(tmp_path, password):
    service = SettingsService(LocalSettings(tmp_path))
    service.pending["existing"] = "previous"
    review = ImportReview.from_export(
        1, {"sources": {"default": {}}, "scales": {"front": {}}}, {}
    )
    assert review.legacy
    writes = []

    def fail(**changes):
        writes.append(changes)
        raise OSError("disk full")

    with pytest.raises(OSError if password == "1234" else ValueError):
        review.apply(service, ["user", "secret", password], fail)
    assert len(writes) == (1 if password == "1234" else 0)
    assert service.pending == {"existing": "previous"}
    assert review.sources == {"default": {}} and review.scales == {"front": {}}
