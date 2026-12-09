"""SCOOP provenance tables written beside the OMOP CDM export."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from sqlalchemy import Float, Integer, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ExportStatus(StrEnum):
    """Whether a case's treatment events reached the OMOP export."""

    EXPORTED = "exported"
    PATIENT_ONLY = "patient_only"


class CourseEndReason(StrEnum):
    """Why a generated treatment course stopped where it did."""

    CYCLE_HORIZON_REACHED = "cycle_horizon_reached"
    SAMPLED_REPEAT_STOP = "sampled_repeat_stop"
    SOURCE_DEFINED_END = "source_defined_end"
    NO_DATED_SCHEDULE = "no_dated_schedule"


class ScoopBase(DeclarativeBase):
    """Declarative base for SCOOP-owned tables."""


class ScoopGenerationRun(ScoopBase):
    __tablename__ = "scoop_generation_run"

    run_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[str] = mapped_column(Text)
    requested_cases: Mapped[int] = mapped_column(Integer)
    seed_start: Mapped[int] = mapped_column(Integer)
    seed_end: Mapped[int] = mapped_column(Integer)
    max_cycles: Mapped[int] = mapped_column(Integer)
    hemonc_snapshot: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    reference_date: Mapped[str] = mapped_column(Text)


class ScoopCaseMetadata(ScoopBase):
    __tablename__ = "scoop_case_metadata"

    person_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seed: Mapped[int] = mapped_column(Integer)
    profile_id: Mapped[str] = mapped_column(Text)
    routed_profile: Mapped[str | None] = mapped_column(Text)
    regimen_type: Mapped[str | None] = mapped_column(Text)
    schedule_status: Mapped[str | None] = mapped_column(Text)
    schedule_reason: Mapped[str | None] = mapped_column(Text)
    export_status: Mapped[str] = mapped_column(Text)
    export_reason: Mapped[str | None] = mapped_column(Text)
    schedule_policy: Mapped[str] = mapped_column(Text)
    course_end_reason: Mapped[str | None] = mapped_column(Text)
    max_cycle_observed: Mapped[int | None] = mapped_column(Integer)
    course_start_date: Mapped[str | None] = mapped_column(Text)
    course_end_date: Mapped[str | None] = mapped_column(Text)
    source_sig_ids_json: Mapped[str] = mapped_column(Text)
    source_regimen_cuis_json: Mapped[str] = mapped_column(Text)
    source_variant_cuis_json: Mapped[str] = mapped_column(Text)
    graph_sample_json: Mapped[str] = mapped_column(Text)
    treatment_episode_json: Mapped[str | None] = mapped_column(Text)
    regimen_concept_misses: Mapped[int] = mapped_column(Integer)


class ScoopEventContext(ScoopBase):
    __tablename__ = "scoop_event_context"

    person_id: Mapped[int] = mapped_column(Integer)
    event_table: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_date: Mapped[str | None] = mapped_column(Text)
    treatment_decision_index: Mapped[int] = mapped_column(Integer)
    protocol_id: Mapped[str | None] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(Text)
    phase_id: Mapped[str | None] = mapped_column(Text)
    phase_sequence_index: Mapped[int | None] = mapped_column(Integer)
    regimen_cui: Mapped[int | None] = mapped_column(Integer)
    regimen_name: Mapped[str | None] = mapped_column(Text)
    variant_cui: Mapped[int | None] = mapped_column(Integer)
    variant_name: Mapped[str | None] = mapped_column(Text)
    cycle_number: Mapped[int | None] = mapped_column(Integer)
    day_of_cycle: Mapped[int | None] = mapped_column(Integer)
    fraction_number: Mapped[int | None] = mapped_column(Integer)
    component_hemonc_cui: Mapped[int | None] = mapped_column(Integer)
    component_name: Mapped[str | None] = mapped_column(Text)
    planned_dose: Mapped[float | None] = mapped_column(Float)
    planned_dose_unit: Mapped[str | None] = mapped_column(Text)
    route: Mapped[str | None] = mapped_column(Text)
    timing_status: Mapped[str | None] = mapped_column(Text)
    source_sig_id: Mapped[int | None] = mapped_column(Integer)


class ScoopDistributionCount(ScoopBase):
    __tablename__ = "scoop_distribution_counts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    routed_profile: Mapped[str | None] = mapped_column(Text)
    regimen_type: Mapped[str | None] = mapped_column(Text)
    schedule_status: Mapped[str | None] = mapped_column(Text)
    patient_count: Mapped[int] = mapped_column(Integer)


def column_values(model: type[ScoopBase], row: dict[str, Any]) -> dict[str, Any]:
    """Pick one model's column values from a wider row dict, requiring every column."""

    columns = [column.key for column in model.__table__.columns]
    missing = [key for key in columns if key not in row]
    if missing:
        raise KeyError(f"{model.__tablename__} row is missing columns: {missing}")
    return {key: row[key] for key in columns}
