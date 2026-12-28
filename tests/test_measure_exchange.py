import json
import subprocess
import sys


def measure(*options):
    output = subprocess.check_output(
        [sys.executable, "-m", "scripts.measure_exchange", "--prepare-only", *options]
    )
    return json.loads(output)


def test_shared_profile_needs_only_one_control_pass():
    result = measure("--size", "201", "--devices", "3")
    assert result["samples"] == 5
    assert result["metrics"]["odata_wait_sum_ms"]["median"] > 0
    assert result["requests"] == {"$metadata": 1, "$count": 2, "Catalog_Goods": 4}
    assert "upload_ms" not in result["metrics"]


def test_failure_does_not_discard_other_source():
    result = measure(
        "--size",
        "1",
        "--devices",
        "2",
        "--profiles",
        "2",
        "--sources",
        "2",
        "--fail-first",
    )
    assert result["failed_profiles"] == ["p0"]
    assert result["requests"]["Catalog_Goods"] == 1
