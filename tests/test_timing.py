from __future__ import annotations

import random
from datetime import date
from pathlib import Path

import yaml

from scoop.guidelines.graph import NumericDistribution, TransformationGraph
from scoop.schedule.timing import random_date

PROFILES_ROOT = Path(__file__).resolve().parents[1] / "scoop" / "profiles"


def test_random_date_repeats_for_a_seed() -> None:
    assert random_date(2024, random.Random(7)) == random_date(2024, random.Random(7))


def test_random_date_spreads_cases_across_the_diagnosis_year() -> None:
    dates = {random_date(2024, random.Random(seed)) for seed in range(100)}

    assert len(dates) > 50
    assert all(date(2024, 1, 1) <= value <= date(2024, 12, 31) for value in dates)


def test_numeric_distribution_rounds_configured_and_default_decimals() -> None:
    for decimals, expected_places in ((1, 1), (None, 6)):
        distribution = NumericDistribution(mean=80, sd=15, decimals=decimals)

        value = distribution.sample(random.Random(7))

        assert value == round(value, expected_places)


def test_profile_yaml_decimals_reach_the_sampled_weight() -> None:
    raw = yaml.safe_load((PROFILES_ROOT / "nsclc" / "nsclc.yaml").read_text())
    graph = TransformationGraph.model_validate(raw["graph"])
    weight = graph.nodes["person.weight"]

    assert weight.built_distribution.decimals == 1
    for seed in range(20):
        value = weight.built_distribution.sample(random.Random(seed))
        assert value == round(value, 1)
