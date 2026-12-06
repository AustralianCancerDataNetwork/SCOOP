from __future__ import annotations
import random
from datetime import date
from typing import Dict, Any, Callable, Optional
from pydantic import BaseModel
import logging

logger = logging.getLogger(__name__)
_ACTIVE_SIMULATION_CONTEXT: Any | None = None
_CASE_RNG_STREAM_SALTS = {
    "diagnosis_date": 0x5C00_0002,
    "modifier": 0x5C00_0003,
    "clinical_field": 0x5C00_0004,
    "graph": 0x5C00_0012,
}

def set_active_simulation_context(context: Any) -> None:
    global _ACTIVE_SIMULATION_CONTEXT
    _ACTIVE_SIMULATION_CONTEXT = context

def get_active_simulation_context() -> Any | None:
    return _ACTIVE_SIMULATION_CONTEXT


def reference_date_for_simulation() -> date:
    """Return the fixed reference date configured for the active run."""

    context = get_active_simulation_context()
    reference_date = getattr(context, "reference_date", None)
    if not isinstance(reference_date, date):
        raise RuntimeError("A reference date is required for reproducible runs.")
    return reference_date


def rng_for_case(stream: str, *, fallback_seed: int | None = None) -> random.Random:
    """Return an independently seeded RNG for one active case and stream."""

    try:
        salt = _CASE_RNG_STREAM_SALTS[stream]
    except KeyError as exc:
        raise ValueError(f"Unknown case RNG stream {stream!r}.") from exc
    context = get_active_simulation_context()
    seed = getattr(context, "case_seed", None)
    if seed is None:
        seed = fallback_seed
    if seed is None:
        raise RuntimeError("A case seed is required for deterministic sampling.")
    if context is not None:
        if getattr(context, "case_rng_seed", None) != int(seed):
            context.case_rng_seed = int(seed)
            context.case_rngs = {}
        rngs = getattr(context, "case_rngs", None)
        if rngs is None:
            rngs = {}
            context.case_rngs = rngs
        if stream not in rngs:
            rngs[stream] = random.Random(int(seed) ^ salt)
        return rngs[stream]
    return random.Random(int(seed) ^ salt)


class CancerProfile(BaseModel):
    """
    Defines a disease-specific profile with:
    - distributions for sampling Person attributes
    - logic to derive Condition_Occurrence
    - logic to derive Treatment_Episode
    - logic to derive Treatment_Response
    """

    name: str
    distributions: Dict[str, Any]  # validated into ObjectConfig later
    condition_logic: Callable[[dict], dict]
    treatment_logic: Callable[[dict, dict], dict]

    def sample_person(self, overrides: Optional[dict] = None):
        """Sample distributions → Person fields"""
        from scoop.patients.person import Person

        base = {k: dist.sample() for k, dist in self.distributions.items()}
        if overrides:
            base.update(overrides)

        return Person(**base)

    def derive_condition(self, person_fields: dict):
        """Apply disease logic → Condition fields"""
        return self.condition_logic(person_fields)

    def derive_treatment(self, person_fields: dict, condition_fields: dict):
        """Apply treatment decision logic → Treatment fields"""
        return self.treatment_logic(person_fields, condition_fields)

    def generate_case(self, overrides: Optional[dict] = None):
        """
        Full case synthesis:
        Person → Condition → Treatment
        """
        person = self.sample_person(overrides)
        p_fields = person.model_dump()

        cond_fields = self.derive_condition(p_fields)

        from scoop.patients.condition_occurrence import Condition_Occurrence
        condition = Condition_Occurrence(person=person, **cond_fields)

        treat_fields = self.derive_treatment(p_fields, cond_fields)

        from scoop.patients.treatment_episode import Treatment_Episode
        regimen = Treatment_Episode(
            person_id=person.person_id,
            condition_occurrence_id=condition.condition_occurrence_id,
            **treat_fields
        )

        # attach where needed:
        person.condition = condition
        condition.regimen = regimen
        return person
