"""Before/after diff of analysis baselines (shown to the owner before any baseline is re-recorded).

Usage: python -m tests.regression.diff_baselines <old prompt version> <folder with new recordings>
Example: python -m tests.regression.diff_baselines issue-analysis/v1 C:/temp/preview-analysis-v1.1
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from tests.regression import harness

SCALARS = ("classification", "summary", "confidence", "recommendation")
LISTS = ("missing_information", "suggested_acceptance_criteria", "questions", "assumptions")


def _facts(output: dict[str, Any], key: str, field: str) -> list[str]:
    return [str(item.get(field, "")) for item in output.get(key, []) or []]


def _refs(output: dict[str, Any], key: str) -> list[str]:
    return [f"#{item.get('number')}" for item in output.get(key, []) or []]


def diff_entry(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    before = (old or {}).get("output", {})
    after = new["output"]
    for name in SCALARS:
        if before.get(name) != after.get(name):
            lines.append(f"  {name}: {before.get(name)!r}\n    -> {after.get(name)!r}")
    for key, field in (("observed_facts", "statement"), ("constraints", "quote")):
        if _facts(before, key, field) != _facts(after, key, field):
            lines.append(f"  {key}: {_facts(before, key, field)}\n    -> {_facts(after, key, field)}")
    for name in LISTS:
        removed = [x for x in before.get(name, []) if x not in after.get(name, [])]
        added = [x for x in after.get(name, []) if x not in before.get(name, [])]
        if removed or added:
            lines.append(f"  {name}: removed {removed}; added {added}")
    for key in ("duplicate_candidates", "resolved_candidates"):
        if _refs(before, key) != _refs(after, key):
            lines.append(f"  {key}: {_refs(before, key)} -> {_refs(after, key)} (v1.1 leaves them to the Evidence Check)")
    old_failures = set((old or {}).get("known_failures", {}))
    new_failures = set(new.get("known_failures", {}))
    if old_failures != new_failures:
        lines.append(f"  checks failing: {sorted(old_failures)} -> {sorted(new_failures)}")
        for name in sorted(new_failures - old_failures):
            lines.append(f"    NEW {name}: {new['known_failures'][name]}")
        for name in sorted(old_failures - new_failures):
            lines.append(f"    FIXED {name}")
    return lines or ["  no change in the compared fields or checks"]


def main(old_version: str, new_folder: Path) -> int:
    for new_path in sorted(new_folder.glob("*.json")):
        new_data = json.loads(new_path.read_text(encoding="utf-8"))
        old_path = harness.recording_path(new_data["suite"], new_data["model"], old_version)
        old_data = json.loads(old_path.read_text(encoding="utf-8")) if old_path.exists() else {"issues": {}}
        print(f"=== {new_data['suite']}: {old_version} -> {new_data['prompt_version']} ({new_data['model']})")
        for number, entry in new_data["issues"].items():
            print(f"#{number}")
            print("\n".join(diff_entry(old_data["issues"].get(number), entry)))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1], Path(sys.argv[2])))
