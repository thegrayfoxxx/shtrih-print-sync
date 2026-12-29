from contextlib import nullcontext

import pytest

from shtrih_print_sync.application.results import OutcomeStatus, UploadResult
from shtrih_print_sync.domain.catalog import CatalogResult, Product
from shtrih_print_sync.domain.settings import Scale, Settings
from shtrih_print_sync.infrastructure import jobs


@pytest.mark.parametrize("prepared", [None, {"profile": CatalogResult([], [])}])
def test_unknown_action_stops_before_any_exchange(tmp_path, monkeypatch, prepared):
    def forbidden(*args, **kwargs):
        pytest.fail("Неизвестная операция не должна начинать обмен")

    monkeypatch.setattr(jobs, "operation_lock", forbidden)
    with pytest.raises(ValueError, match="Неизвестная операция"):
        jobs.run_scales(
            Settings({}, {}, {}),
            ["front"],
            "preview",  # ty: ignore[invalid-argument-type]
            forbidden,
            forbidden,
            forbidden,
            prepared=prepared,
            diagnostics_directory=tmp_path,
        )


@pytest.mark.parametrize(
    ("tracked", "stage", "error", "propagates"),
    [
        (True, "upload", ValueError, False),
        (True, "upload", RuntimeError, True),
        (True, "format", ValueError, True),
        (False, "upload", RuntimeError, False),
        (False, "format", ValueError, False),
    ],
)
def test_upload_error_boundary(
    tmp_path, monkeypatch, tracked, stage, error, propagates
):
    scale = Scale("Весы", "localhost", 1111, 0, "password", "profile")
    catalog = CatalogResult([Product(1, 1, "Сыр", 1200)], [])
    events = []
    outcomes = []

    def upload(*args, **kwargs):
        events.append("upload")
        if stage == "upload":
            raise error("PRIVATE")
        return UploadResult(1, 1)

    def fail_format(*args, **kwargs):
        events.append("format")
        raise error("PRIVATE")

    monkeypatch.setattr(jobs, "operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(jobs, "upload_scale", upload)
    monkeypatch.setattr(jobs, "format_upload", fail_format)
    with pytest.raises(error, match="PRIVATE") if propagates else nullcontext():
        jobs.run_scales(
            Settings({}, {}, {"front": scale}),
            ["front"],
            "sync",
            lambda _: "30",
            lambda _: None,
            outcomes.append,
            prepared={"profile": catalog},
            diagnostics_directory=tmp_path,
            before_upload=events.append if tracked else None,
        )

    expected = ["front"] if tracked else []
    expected.append("upload")
    if stage == "format":
        expected.append("format")
    assert events == expected
    if propagates:
        assert not outcomes
    else:
        (outcome,) = outcomes
        assert outcome.status is OutcomeStatus.ERROR
        assert ("PRIVATE" in outcome.message) is (error is ValueError)
