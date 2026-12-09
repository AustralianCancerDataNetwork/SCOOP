"""OMOP concepts owned by the omop-semantics runtime."""

from enum import StrEnum

from omop_semantics.runtime.default_valuesets import runtime

SEMANTICS_REFERENCE_PREFIX = "semantics:"


class TreatmentIntent(StrEnum):
    """Treatment intent label shared by the answer key and OMOP export."""

    CURATIVE = "curative"
    NON_CURATIVE = "non_curative"

    @classmethod
    def from_curative_flag(cls, curative: bool | None) -> "TreatmentIntent | None":
        if curative is None:
            return None
        return cls.CURATIVE if curative else cls.NON_CURATIVE


def concept_id(value: int | str) -> int:
    """Return a concept ID, resolving a `semantics:<namespace>.<group>.<member>` reference."""

    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise TypeError(f"Concept ID must be an integer or semantics reference: {value!r}")
    if not value.startswith(SEMANTICS_REFERENCE_PREFIX):
        raise ValueError(f"Concept ID must be an integer or semantics reference: {value!r}")
    resolved: object = runtime
    path = value.removeprefix(SEMANTICS_REFERENCE_PREFIX)
    try:
        for part in path.split("."):
            resolved = getattr(resolved, part)
    except AttributeError as exc:
        raise ValueError(f"Unknown omop-semantics reference: {value!r}") from exc
    if isinstance(resolved, bool) or not isinstance(resolved, int):
        raise TypeError(f"omop-semantics reference is not a concept: {value!r}")
    return int(resolved)


def optional_concept_id(value: int | str | None) -> int | None:
    return None if value is None else concept_id(value)


def disease_episode_concept_id() -> int:
    return int(runtime.types.disease_episode_types.episode_of_care)


def treatment_regimen_concept_id() -> int:
    return int(runtime.types.treatment_episode_types.treatment_regimen)


def treatment_cycle_concept_id() -> int:
    return int(runtime.types.treatment_episode_types.treatment_cycle)


def drug_exposure_field_concept_id() -> int:
    return int(runtime.modifiers.modifier_fields.drug_exposure_id)


def procedure_occurrence_field_concept_id() -> int:
    return int(runtime.modifiers.modifier_fields.procedure_occurrence_id)


def condition_occurrence_field_concept_id() -> int:
    return int(runtime.modifiers.modifier_fields.condition_occurrence_id)


def episode_id_field_concept_id() -> int:
    return int(runtime.modifiers.modifier_fields.episode_id)


def intent_concept_id(intent: TreatmentIntent) -> int:
    values = runtime.treatment_modifiers.treatment_intent
    if intent is TreatmentIntent.CURATIVE:
        return int(values.curative)
    return int(values.palliative)
