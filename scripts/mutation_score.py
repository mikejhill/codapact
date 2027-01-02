"""Score a mutmut run against the floor in ``.mutation-floor``.

Usage::

    mutmut results --all true > mutation-report/results.txt
    python scripts/mutation_score.py --results mutation-report/results.txt

Pass one ``--results`` file per CI shard to score them together. The score is
killed / (killed + survived + timeout + suspicious + no tests). A run with any mutant
left unchecked has no score: it is an execution failure, not evidence about the suite.

Writes ``report.md`` (score by module) and ``survivors.txt`` to ``--output``, and the
verdict, score, and floor to ``$GITHUB_OUTPUT`` when set.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# A mutant no test even runs is as undetected as one that survives.
UNDETECTED = ("survived", "no tests", "timeout", "suspicious")
JUDGED = ("killed", *UNDETECTED)
PASS, BELOW_FLOOR, EXECUTION_FAILURE = "pass", "below-floor", "execution-failure"


def read_floor(path: Path) -> float:
    """Return the floor: exactly one number from 0 to 100."""
    text = path.read_text("utf-8").strip()
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", text) or float(text) > 100:
        raise ValueError(f"{path.name} must hold one number from 0 to 100, found {text!r}")
    return float(text)


def parse(results: str) -> dict[str, str]:
    """Return the status of each mutant in ``mutmut results --all true`` output."""
    statuses = {}
    for line in results.splitlines():
        name, sep, status = line.strip().rpartition(": ")
        if sep and "__mutmut_" in name:
            statuses[name] = status
    return statuses


def module_of(mutant: str) -> str:
    """Return the module a mutant is in: mutmut prefixes its function with ``x``."""
    return re.split(r"\.x(?:_|ǁ)", mutant, maxsplit=1)[0]


def percent(counts: Counter[str]) -> float:
    """Return the share of judged mutants that the tests killed."""
    return 100.0 * counts["killed"] / sum(counts[status] for status in JUDGED)


def evaluate(statuses: dict[str, str], floor: float) -> tuple[str, float | None]:
    """Return the verdict, and the score unless the run is incomplete."""
    counts = Counter(statuses.values())
    judged = sum(counts[status] for status in JUDGED)
    if not judged or judged + counts["skipped"] != len(statuses):
        return EXECUTION_FAILURE, None
    score = percent(counts)
    return PASS if score >= floor else BELOW_FLOOR, score


def report(statuses: dict[str, str], floor: float) -> str:
    """Return the Markdown summary, with the weakest modules first."""
    verdict, score = evaluate(statuses, floor)
    counts = Counter(statuses.values())
    shown = "none" if score is None else f"{score:.2f}%"
    lines = [
        f"Mutation score: **{shown}** (floor {floor:g}%, {verdict})",
        "",
        ", ".join(f"{count} {status}" for status, count in counts.most_common()) or "No mutants",
        "",
        "| Module | Score | Killed | Undetected |",
        "| --- | --- | --- | --- |",
    ]
    modules: dict[str, Counter[str]] = {}
    for name, status in statuses.items():
        modules.setdefault(module_of(name), Counter())[status] += 1
    judged = {name: c for name, c in modules.items() if any(c[status] for status in JUDGED)}
    for name, c in sorted(judged.items(), key=lambda item: (percent(item[1]), item[0])):
        undetected = sum(c[status] for status in UNDETECTED)
        lines.append(f"| `{name}` | {percent(c):.1f}% | {c['killed']} | {undetected} |")
    return "\n".join(lines) + "\n"


def _append(variable: str, text: str) -> None:
    if target := os.environ.get(variable):
        with Path(target).open("a", encoding="utf-8") as handle:
            handle.write(text)


def _merge(paths: Iterable[Path]) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for path in paths:
        shard = parse(path.read_text("utf-8"))
        if not shard:
            raise ValueError(f"{path} has no mutants")
        if repeated := statuses.keys() & shard.keys():
            raise ValueError(f"{path} repeats {min(repeated)}")
        statuses.update(shard)
    return statuses


def main(argv: list[str] | None = None) -> int:
    """Write the report; exit 3 below the floor and 1 without a valid score."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--results", type=Path, nargs="+", required=True)
    parser.add_argument("--floor-file", type=Path, default=ROOT / ".mutation-floor")
    parser.add_argument("--output", type=Path, default=Path("mutation-report"))
    args = parser.parse_args(argv)
    try:
        floor = read_floor(args.floor_file)
        statuses = _merge(args.results)
    except (OSError, ValueError) as error:
        print(f"cannot score the mutation run: {error}", file=sys.stderr)
        _append("GITHUB_OUTPUT", f"verdict={EXECUTION_FAILURE}\n")
        return 1
    verdict, score = evaluate(statuses, floor)
    summary = report(statuses, floor)
    survivors = sorted(
        f"{name}: {status}" for name, status in statuses.items() if status != "killed"
    )
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "report.md").write_text(summary, "utf-8")
    (args.output / "survivors.txt").write_text("\n".join(survivors) + "\n", "utf-8")
    print(summary)
    _append("GITHUB_STEP_SUMMARY", summary)
    shown = "" if score is None else f"{score:.2f}"
    _append("GITHUB_OUTPUT", f"verdict={verdict}\nscore={shown}\nfloor={floor:g}\n")
    return {PASS: 0, EXECUTION_FAILURE: 1, BELOW_FLOOR: 3}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
