from __future__ import annotations

import re
from pathlib import Path

import pytest

SCOOP_ROOT = Path(__file__).resolve().parents[1] / "scoop"
_FORBIDDEN = (
    re.compile(r"\bdate\.today\s*\("),
    re.compile(r"\bdatetime\.(?:now|today)\s*\("),
    re.compile(r"\bSystemRandom\b"),
    re.compile(r"\brng\s+or\s+random\b"),
    re.compile(r"\brandom\.(?!Random\b)\w+\s*\("),
)


@pytest.mark.parametrize("source_path", sorted(SCOOP_ROOT.rglob("*.py")))
def test_cohort_code_has_no_unseeded_time_or_random_fallbacks(source_path: Path) -> None:
    source = source_path.read_text()
    violations = [
        f"{source_path.relative_to(SCOOP_ROOT)}:{line_number}: {pattern.pattern}"
        for line_number, line in enumerate(source.splitlines(), start=1)
        for pattern in _FORBIDDEN
        if pattern.search(line)
    ]
    assert not violations, "\n".join(violations)
