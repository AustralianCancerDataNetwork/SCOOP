from datetime import date
from pathlib import Path

from scoop.cli import _parser
from scoop.export.synthetic_cohort import DEFAULT_REFERENCE_DATE, SyntheticCohortOptions


def test_synthetic_cohort_reference_date_defaults_to_fixed_date() -> None:
    args = _parser().parse_args(
        [
            "export-synthetic-cohort",
            "--output",
            "cohort.sqlite",
            "--hemonc-snapshot",
            "hemonc.sqlite",
        ]
    )

    assert args.reference_date == date(2025, 12, 31)
    assert args.event_context_csv is None
    assert SyntheticCohortOptions(
        hemonc_snapshot=Path("hemonc.sqlite"),
        output=Path("cohort.sqlite"),
    ).reference_date == DEFAULT_REFERENCE_DATE


def test_synthetic_cohort_reference_date_accepts_override() -> None:
    args = _parser().parse_args(
        [
            "export-synthetic-cohort",
            "--output",
            "cohort.sqlite",
            "--hemonc-snapshot",
            "hemonc.sqlite",
            "--reference-date",
            "2026-12-06",
            "--event-context-csv",
            "context.csv",
        ]
    )

    assert args.reference_date == date(2026, 12, 6)
    assert args.event_context_csv == Path("context.csv")
