import json
import subprocess
import sys
from pathlib import Path

REPORT = Path(__file__).resolve().parents[1] / "scripts/quality.py"


def report(root):
    result = subprocess.run(
        [sys.executable, str(REPORT), "--json"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_report_separates_sources_tests_and_nested_functions(tmp_path):
    for folder in ("src", "tests"):
        (tmp_path / folder).mkdir()
    body = "".join(f"    x += {i}\n" for i in range(16))
    (tmp_path / "src/example.py").write_text(
        "class Example:\n"
        "    def run(self, x):\n"
        "        def nested():\n"
        "            if x: return 1\n"
        "        if x and self:\n"
        "            for i in range(x): print(i)\n"
        "        return nested()\n"
        "def first(x):\n" + body + "def second(x):\n" + body
    )
    (tmp_path / "tests/test_example.py").write_text(
        "@pytest.fixture\ndef sample(x):\n" + body
    )
    data = report(tmp_path)
    functions = data["src"]["functions"]
    run = functions["src/example.py:Example.run"]
    assert (run["complexity"], run["depth"]) == (4, 2)
    assert functions["src/example.py:Example.run.nested"]["complexity"] == 2
    assert len(data["src"]["duplicates"]) == 1
    duplicate = data["src"]["duplicates"][0]
    assert duplicate["lines"] == 16
    assert "first" in duplicate["first"] and "second" in duplicate["second"]
    assert data["tests"]["duplicates"] == []
    assert (
        data["tests"]["functions"]["tests/test_example.py:sample"]["kind"] == "fixture"
    )


def test_threshold_and_elif_depth(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    body = "".join(f"    x += {i}\n" for i in range(14))
    text = (
        "def one(x):\n" + body + "    return 1\n"
        "def two(x):\n" + body + "    return 2\n"
        "def pick(x):\n"
        "    if x == 1: return 1\n"
        "    elif x == 2: return 2\n"
        "    else: return 0\n"
    )
    path = source / "sample.py"
    path.write_text(text)
    data = report(tmp_path)["src"]
    assert not data["duplicates"]
    assert data["functions"]["src/sample.py:pick"]["depth"] == 1
    path.write_text(text.replace("return 2", "return 1  # same code"))
    assert report(tmp_path)["src"]["duplicates"][0]["lines"] == 15
