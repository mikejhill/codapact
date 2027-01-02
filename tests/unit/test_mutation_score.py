"""Mutation results are scored against the floor, and an incomplete run has no score."""

from __future__ import annotations

import fnmatch
import importlib.util
import re
from pathlib import Path

import pytest

from tests.support import ROOT

spec = importlib.util.spec_from_file_location(
    "mutation_score", ROOT / "scripts" / "mutation_score.py"
)
assert spec is not None and spec.loader is not None
mutation_score = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mutation_score)

CORE = """
    codapact.core.net.x_a__mutmut_1: killed
    codapact.core.net.x_a__mutmut_2: killed
    codapact.core.net.xǁHttpǁsend__mutmut_1: killed
    codapact.core.net.xǁHttpǁsend__mutmut_2: survived
"""
MODEL = """
    codapact.model.api.x__b__mutmut_1: no tests
"""


def _statuses(**counts: int) -> dict[str, str]:
    return {
        f"m.x_f__mutmut_{status}{number}": status.replace("_", " ")
        for status, count in counts.items()
        for number in range(count)
    }


@pytest.mark.parametrize(
    ("counts", "floor", "verdict"),
    [
        ({"killed": 9, "survived": 1}, 90.0, "pass"),
        ({"killed": 9, "survived": 1, "skipped": 5}, 90.0, "pass"),
        ({"killed": 8, "survived": 1, "timeout": 1}, 90.0, "below-floor"),
        ({"killed": 9, "no_tests": 2}, 90.0, "below-floor"),
        ({"killed": 10, "not_checked": 1}, 50.0, "execution-failure"),
        ({"killed": 10, "check_was_interrupted_by_user": 1}, 50.0, "execution-failure"),
        ({"skipped": 1}, 0.0, "execution-failure"),
        ({}, 0.0, "execution-failure"),
    ],
)
def test_evaluate(counts: dict[str, int], floor: float, verdict: str) -> None:
    result, score = mutation_score.evaluate(_statuses(**counts), floor)
    assert result == verdict
    assert (score is None) == (verdict == "execution-failure")


@pytest.mark.parametrize("text", ["", "abc", "70 80", "101", "-1", "６０"])
def test_floor_must_be_one_percentage(tmp_path: Path, text: str) -> None:
    (tmp_path / "floor").write_text(text, "utf-8")
    with pytest.raises(ValueError, match="one number from 0 to 100"):
        mutation_score.read_floor(tmp_path / "floor")


def _main(tmp_path: Path, floor: str, *results: str) -> int:
    (tmp_path / "floor").write_text(floor + "\n")
    paths = []
    for number, text in enumerate(results):
        paths.append(tmp_path / f"{number}.txt")
        paths[-1].write_text(text, "utf-8")
    return mutation_score.main(
        ["--results", *map(str, paths), "--floor-file", str(tmp_path / "floor")]
        + ["--output", str(tmp_path / "out")]
    )


def test_main_scores_the_shards_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert _main(tmp_path, "60", CORE, MODEL) == 0
    assert output.read_text("utf-8") == "verdict=pass\nscore=60.00\nfloor=60\n"
    report = (tmp_path / "out" / "report.md").read_text("utf-8")
    assert report == summary.read_text("utf-8")
    weakest, other = report.splitlines()[-2:]
    assert weakest == "| `codapact.model.api` | 0.0% | 0 | 1 |"
    assert other == "| `codapact.core.net` | 75.0% | 3 | 1 |"
    assert (tmp_path / "out" / "survivors.txt").read_text("utf-8").splitlines() == [
        "codapact.core.net.xǁHttpǁsend__mutmut_2: survived",
        "codapact.model.api.x__b__mutmut_1: no tests",
    ]


def test_main_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "output"
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert _main(tmp_path, "61", CORE, MODEL) == 3
    assert _main(tmp_path, "60", CORE.replace("survived", "not checked"), MODEL) == 1
    assert _main(tmp_path, "high", CORE) == 1
    assert _main(tmp_path, "60", CORE, "") == 1  # an empty shard
    assert _main(tmp_path, "60", CORE, CORE) == 1  # overlapping shards
    missing = ["--results", str(tmp_path / "missing.txt"), "--output", str(tmp_path / "out")]
    assert mutation_score.main(missing) == 1
    assert output.read_text("utf-8").count("verdict=execution-failure") == 5


def test_the_committed_floor_is_valid() -> None:
    assert mutation_score.read_floor(ROOT / ".mutation-floor") > 0


def test_every_mutant_is_in_exactly_one_shard() -> None:
    """Shards split mutants by number, so a new module needs no change to the workflow."""
    workflow = (ROOT / ".github" / "workflows" / "mutation.yml").read_text("utf-8")
    shards = re.search(r"^ +shard: \[([\d, ]+)\]$", workflow, re.MULTILINE)
    pattern = re.search(r'mutmut run .*"(\*__mutmut_\*\$SHARD)"', workflow)
    assert shards and pattern
    patterns = [pattern[1].replace("$SHARD", shard) for shard in shards[1].split(", ")]
    for number in range(1, 200):
        name = f"codapact.new_module.x_f__mutmut_{number}"
        assert sum(fnmatch.fnmatch(name, pattern) for pattern in patterns) == 1
