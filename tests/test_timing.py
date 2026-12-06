from __future__ import annotations

import random
from datetime import date

from scoop.schedule.timing import random_date


def test_random_date_repeats_for_a_seed() -> None:
    assert random_date(2024, random.Random(7)) == random_date(2024, random.Random(7))


def test_random_date_spreads_cases_across_the_diagnosis_year() -> None:
    dates = {random_date(2024, random.Random(seed)) for seed in range(100)}

    assert len(dates) > 50
    assert all(date(2024, 1, 1) <= value <= date(2024, 12, 31) for value in dates)
