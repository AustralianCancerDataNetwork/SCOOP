from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from scoop.guidelines.graph import DiscreteDistribution, NumericDistribution
from scoop.guidelines.sampling import ObjectConfig
from scoop.patients.build import build_case_bundle
from scoop.patients.person import Person
from scoop.profiles.context import (
    CancerProfile,
    get_active_simulation_context,
    rng_for_case,
    seeded_rng_for_stream,
    set_active_simulation_context,
)


def _activate_context(*, seed: int | None, reference_date: date | None) -> None:
    set_active_simulation_context(
        SimpleNamespace(
            case_seed=seed,
            case_rng_seed=None,
            case_rngs={},
            reference_date=reference_date,
        )
    )


def test_seed_and_stream_pairs_do_not_collide() -> None:
    previous = get_active_simulation_context()
    try:
        _activate_context(seed=0, reference_date=date(2025, 12, 31))
        diagnosis_state = rng_for_case("diagnosis_date").getstate()

        _activate_context(seed=1, reference_date=date(2025, 12, 31))
        modifier_state = rng_for_case("modifier").getstate()

        assert diagnosis_state != modifier_state
        entry_state = seeded_rng_for_stream(0, "entry_graph").getstate()
        tail_state = seeded_rng_for_stream(1, "tail_graph").getstate()
        assert entry_state != tail_state
    finally:
        set_active_simulation_context(previous)


def test_pre_sampled_case_build_requires_both_context_values() -> None:
    previous = get_active_simulation_context()
    try:
        _activate_context(seed=None, reference_date=date(2025, 12, 31))
        with pytest.raises(RuntimeError, match="case seed"):
            build_case_bundle(graph_sample={})

        _activate_context(seed=3, reference_date=None)
        with pytest.raises(RuntimeError, match="reference date"):
            build_case_bundle(graph_sample={})
    finally:
        set_active_simulation_context(previous)


def test_sampling_wrappers_pass_a_seeded_rng_to_distributions() -> None:
    previous = get_active_simulation_context()
    try:
        _activate_context(seed=23, reference_date=date(2025, 12, 31))

        config = ObjectConfig(
            distributions={
                "age": NumericDistribution(mean=70, sd=2, as_int=True),
                "sex": DiscreteDistribution(probs={"female": 1.0}),
            }
        )
        sampled = config.sample()
        assert isinstance(sampled["age"], int)
        assert sampled["sex"] == "female"

        profile = CancerProfile(
            name="fixture",
            distributions=config.distributions,
            condition_logic=lambda _: {},
            treatment_logic=lambda *_: {},
        )
        person = profile.sample_person(overrides={"auto_create_condition": False})
        assert isinstance(person, Person)
        assert person.sex == "female"
    finally:
        set_active_simulation_context(previous)
