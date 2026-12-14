"""Turn a pytest JUnit XML file into a short Markdown summary for the GitHub job summary. Standard library only.

    python .github/scripts/junit_summary.py pytest-agent-api.xml >> "$GITHUB_STEP_SUMMARY"

Shows passed / failed / errors / skipped counts, every failing test, and skips grouped by reason, so an expected
opt-in skip (e.g. a database test with no database configured) is visibly different from a failure.
Never fails the job itself: the pytest step does that.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path


def main(path: str) -> int:
    p = Path(path)
    if not p.exists():
        print(f"### {p.name}\n\nNo test report (the test step did not run or crashed before writing it).")
        return 0
    root = ET.parse(p).getroot()
    cases = root.iter("testcase")
    failed, errors, skipped = [], [], Counter()
    total = 0
    for c in cases:
        total += 1
        name = f"{c.get('classname', '')}::{c.get('name', '')}"
        if c.find("failure") is not None:
            failed.append(name)
        elif c.find("error") is not None:
            errors.append(name)
        elif (s := c.find("skipped")) is not None:
            skipped[(s.get("message") or "no reason given").strip()[:160]] += 1
    passed = total - len(failed) - len(errors) - sum(skipped.values())
    print(f"### {p.stem}\n")
    print(f"| passed | failed | errors | skipped |\n|---|---|---|---|\n| {passed} | {len(failed)} | {len(errors)} | "
          f"{sum(skipped.values())} |\n")
    if failed or errors:
        print("**Failing tests**\n")
        for n in failed + errors:
            print(f"- `{n}`")
        print()
    if skipped:
        print("**Skipped, by reason** (expected skips are opt-in tests whose setting is not configured in CI)\n")
        for reason, n in skipped.most_common():
            print(f"- {n} x {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "pytest.xml"))
