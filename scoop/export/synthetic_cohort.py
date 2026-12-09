"""Create a self-contained SQLite export of a routed synthetic cohort."""

from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from hemonc_alchemy.model import Drugs, Regimens, Sigs, Variants
from omop_alchemy.cdm import model as omop_model
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..patients.build import (
    ScheduleBuildOptions,
    attach_case_schedule,
    build_case_bundle,
)
from ..patients.ids import (
    condition_id_seq,
    drug_exposure_id_seq,
    episode_id_seq,
    measurement_id_seq,
    observation_id_seq,
    person_id_seq,
    procedure_occurrence_id_seq,
)
from ..profiles.context import set_active_simulation_context
from ..profiles.manifest import load_routed_profile
from ..protocols.hemonc.gateway import SqlHemOncGateway
from ..schedule.bridge import ScheduleStatus
from ..schedule.rollout import ScheduleConfig, UnresolvedScheduleError
from ..semantics import TreatmentIntent
from ..vocabulary.gateway import DefaultVocabularyGateway
from .omop import (
    CaseExportError,
    OmopExportConfig,
    create_cdm_sqlite_engine,
    export_case,
)
from .provenance import (
    CourseEndReason,
    ExportStatus,
    ScoopBase,
    ScoopCaseMetadata,
    ScoopDistributionCount,
    ScoopEventContext,
    ScoopGenerationRun,
    ScoopHemoncEvent,
    column_values,
)

_BUNDLE_FIELDS = (
    "condition_occurrences",
    "measurements",
    "observations",
    "drug_exposures",
    "procedures",
    "episodes",
    "episode_events",
)
_BATCH_SIZE_DEFAULT = 200
DEFAULT_REFERENCE_DATE = date(2025, 12, 31)


@dataclass(frozen=True)
class SyntheticCohortOptions:
    """Inputs for a reproducible routed-profile SQLite export."""

    hemonc_snapshot: Path
    output: Path
    reference_date: date = DEFAULT_REFERENCE_DATE
    profile_id: str = "nsclc"
    count: int = 10_000
    seed: int = 0
    max_cycles: int = 35
    batch_size: int = _BATCH_SIZE_DEFAULT
    profile_root: Path | None = None
    progress_callback: Callable[[int, int], None] | None = None
    event_context_csv: Path | None = None


@dataclass
class _CaseBuildContext:
    runtime: Any
    hemonc_gateway: SqlHemOncGateway
    source_session: Session
    vocabulary_gateway: DefaultVocabularyGateway
    max_cycles: int
    timing_cache: dict[int, str | None]
    reference_date: date


@dataclass
class _GenerationContext:
    hemonc_engine: sa.Engine
    vocabulary_engine: sa.Engine
    target_engine: sa.Engine
    runtime: Any
    vocabulary_gateway: DefaultVocabularyGateway


@dataclass
class _SampledCase:
    seed: int
    route: Any
    sample: dict
    case: Any


@dataclass
class _SourceEvidence:
    payloads: list[dict]
    drug_events: list[dict]
    procedure_events: list[dict]
    sig_ids: list[int]
    timing_sequences: list[str | None]
    regimen_cuis: list[int]
    variant_cuis: list[int]
    hemonc_codes: set[str]


@dataclass
class _BundleExport:
    bundle: Any
    status: ExportStatus
    reason: str | None
    event_rows: list[dict]
    payloads: list[dict]


def _create_export_tables(engine: sa.Engine) -> None:
    """Create SCOOP provenance tables; scoop_hemonc_event is deprecated."""

    ScoopBase.metadata.create_all(engine)


def _bundle_rows(bundle: Any) -> list[Any]:
    rows = [bundle.person] if bundle.person is not None else []
    for field in _BUNDLE_FIELDS:
        rows.extend(getattr(bundle, field))
    return rows


def _mapped_concept_ids(row: Any) -> set[int]:
    return {
        value
        for column in sa.inspect(row).mapper.columns
        if column.name.endswith("_concept_id")
        if isinstance((value := getattr(row, column.name, None)), int) and value > 0
    }


def _timing_sequences(
    session: Session,
    sig_ids: list[int],
    cache: dict[int, str | None],
) -> list[str | None]:
    missing = sorted(set(sig_ids) - set(cache))
    if missing:
        rows = session.execute(
            sa.select(Sigs.id, Sigs.timing_sequence).where(Sigs.id.in_(missing))
        )
        found = {sig_id: timing for sig_id, timing in rows}
        cache.update({sig_id: found.get(sig_id) for sig_id in missing})
    return [cache[sig_id] for sig_id in sig_ids]


def _course_end(
    events: list[dict], timing_sequences: list[str | None], max_cycles: int
) -> tuple[int | None, CourseEndReason]:
    cycles = [
        event.get("cycle_number")
        for event in events
        if isinstance(event.get("cycle_number"), int)
    ]
    maximum = max(cycles, default=None)
    repeated = any("(+" in (timing or "") for timing in timing_sequences)
    if maximum == max_cycles and repeated:
        return maximum, CourseEndReason.CYCLE_HORIZON_REACHED
    if repeated:
        return maximum, CourseEndReason.SAMPLED_REPEAT_STOP
    if events:
        return maximum, CourseEndReason.SOURCE_DEFINED_END
    return maximum, CourseEndReason.NO_DATED_SCHEDULE


def _insert_rows(engine: sa.Engine, rows: list[Any]) -> None:
    if not rows:
        return
    with Session(engine) as session:
        session.add_all(rows)
        session.commit()


def _legacy_event_row(link: dict) -> dict:
    cycle = (
        link["cycle_number"]
        if link["event_table"] == "drug_exposure"
        else link["fraction_number"]
    )
    return {**link, "cycle_number": cycle}


def _persist_provenance(
    engine: sa.Engine,
    metadata_rows: list[dict],
    event_rows: list[dict],
) -> None:
    """Persist case metadata, event context and deprecated event rows."""

    with Session(engine) as session, session.begin():
        if metadata_rows:
            session.execute(
                sa.insert(ScoopCaseMetadata),
                [column_values(ScoopCaseMetadata, row) for row in metadata_rows],
            )
        if event_rows:
            session.execute(
                sa.insert(ScoopEventContext),
                [column_values(ScoopEventContext, row) for row in event_rows],
            )
            session.execute(
                sa.insert(ScoopHemoncEvent),
                [
                    column_values(ScoopHemoncEvent, _legacy_event_row(row))
                    for row in event_rows
                ],
            )


_VOCABULARY_METADATA = (
    (omop_model.Vocabulary, "vocabulary_id", "vocabulary_concept_id"),
    (omop_model.Domain, "domain_id", "domain_concept_id"),
    (omop_model.Concept_Class, "concept_class_id", "concept_class_concept_id"),
    (omop_model.Relationship, "relationship_id", "relationship_concept_id"),
)


def _rows_by_key(
    connection: sa.Connection, model: Any, key: str, values: set[Any]
) -> list[dict]:
    if not values:
        return []
    column = model.__table__.c[key]
    statement = sa.select(model.__table__).where(column.in_(sorted(values)))
    return [dict(row) for row in connection.execute(statement).mappings()]


def _maps_to_relationships(connection: sa.Connection, concept_ids: set[int]) -> list[dict]:
    if not concept_ids:
        return []
    relationship = omop_model.Concept_Relationship.__table__
    statement = sa.select(relationship).where(
        relationship.c.concept_id_1.in_(sorted(concept_ids)),
        relationship.c.relationship_id == "Maps to",
        relationship.c.invalid_reason.is_(None),
    )
    return [dict(row) for row in connection.execute(statement).mappings()]


def _read_referenced_vocabulary(
    source: sa.Connection,
    concept_ids: set[int],
    hemonc_codes: set[str],
) -> tuple[dict[int, dict], list[dict], dict[Any, dict[Any, dict]]]:
    concept = omop_model.Concept.__table__
    hemonc_ids = (
        set(
            source.scalars(
                sa.select(concept.c.concept_id).where(
                    concept.c.vocabulary_id == "HemOnc",
                    concept.c.concept_code.in_(sorted(hemonc_codes)),
                )
            )
        )
        if hemonc_codes
        else set()
    )
    relationships = _maps_to_relationships(source, hemonc_ids)
    required = (
        set(concept_ids)
        | hemonc_ids
        | {row["concept_id_2"] for row in relationships}
        | {0}
    )
    concepts = {
        row["concept_id"]: row
        for row in _rows_by_key(source, omop_model.Concept, "concept_id", required)
    }
    missing = sorted(required - set(concepts))
    if missing:
        raise RuntimeError(f"Source OMOP database is missing concepts: {missing[:20]}")

    metadata: dict[Any, dict[Any, dict]] = {model: {} for model, _, _ in _VOCABULARY_METADATA}
    while True:
        wanted = {
            omop_model.Vocabulary: {row["vocabulary_id"] for row in concepts.values()},
            omop_model.Domain: {row["domain_id"] for row in concepts.values()},
            omop_model.Concept_Class: {row["concept_class_id"] for row in concepts.values()},
            omop_model.Relationship: {row["relationship_id"] for row in relationships}
            | {
                row["reverse_relationship_id"]
                for row in metadata[omop_model.Relationship].values()
                if row["reverse_relationship_id"]
            },
        }
        added = False
        referenced: set[int] = set()
        for model, key, concept_key in _VOCABULARY_METADATA:
            rows = _rows_by_key(source, model, key, wanted[model] - set(metadata[model]))
            for row in rows:
                metadata[model][row[key]] = row
                added = True
            referenced.update(
                row[concept_key]
                for row in metadata[model].values()
                if row.get(concept_key) is not None
            )
        new_concepts = _rows_by_key(
            source, omop_model.Concept, "concept_id", referenced - set(concepts)
        )
        for row in new_concepts:
            concepts[row["concept_id"]] = row
            added = True
        if not added:
            return concepts, relationships, metadata


def _copy_omop_references(
    source_engine: sa.Engine,
    target_engine: sa.Engine,
    concept_ids: set[int],
    hemonc_codes: set[str],
) -> None:
    with source_engine.connect() as source:
        concepts, relationships, metadata = _read_referenced_vocabulary(
            source, concept_ids, hemonc_codes
        )
    tables: list[tuple[Any, list[dict]]] = [
        (omop_model.Concept, list(concepts.values())),
        (omop_model.Concept_Relationship, relationships),
        *((model, list(rows.values())) for model, rows in metadata.items()),
    ]
    with target_engine.begin() as target:
        for model, rows in tables:
            if rows:
                target.execute(
                    sqlite_insert(model.__table__).on_conflict_do_nothing(), rows
                )


def _reset_sequences() -> None:
    for sequence in (
        person_id_seq,
        condition_id_seq,
        measurement_id_seq,
        observation_id_seq,
        episode_id_seq,
        drug_exposure_id_seq,
        procedure_occurrence_id_seq,
    ):
        sequence.reset()


def _sample_case(seed: int, context: _CaseBuildContext) -> _SampledCase:
    route = context.runtime.sample_routed_patient(seed=seed)
    active = (
        context.runtime.entry_context
        if route.tail_graph_name is None
        else context.runtime.tail_contexts[route.tail_graph_name]
    )
    active.case_seed = seed
    active.case_rng_seed = seed
    active.case_rngs = {}
    active.reference_date = context.reference_date
    set_active_simulation_context(active)
    sample = route.final_sample
    case = build_case_bundle(sample, include_treatment_episode=True)
    treatment = case.treatment_episode
    if treatment is not None:
        try:
            attach_case_schedule(
                treatment,
                case.condition_occurrence,
                case.person,
                ScheduleBuildOptions(
                    gateway=context.hemonc_gateway,
                    seed=seed,
                    config=ScheduleConfig(max_cycles=context.max_cycles),
                ),
            )
        except UnresolvedScheduleError as exc:
            treatment.schedule_status = ScheduleStatus.UNRESOLVED
            treatment.schedule_reason = exc.reason
    return _SampledCase(seed, route, sample, case)


def _source_evidence(
    sampled: _SampledCase, context: _CaseBuildContext
) -> _SourceEvidence:
    treatment = sampled.case.treatment_episode
    drug_events, procedure_events = treatment.roll_events() if treatment else ([], [])
    payloads = [*drug_events, *procedure_events]
    sig_ids = sorted(
        {event["source_sig_id"] for event in payloads if event.get("source_sig_id") is not None}
    )
    regimen_cuis = sorted(
        {event["regimen_cui"] for event in payloads if event.get("regimen_cui") is not None}
    )
    variant_cuis = sorted(
        {event["variant_cui"] for event in payloads if event.get("variant_cui") is not None}
    )
    codes = {
        str(value)
        for value in (
            [event.get("component_hemonc_cui") for event in payloads]
            + regimen_cuis
            + variant_cuis
        )
        if value is not None
    }
    return _SourceEvidence(
        payloads,
        drug_events,
        procedure_events,
        sig_ids,
        _timing_sequences(context.source_session, sig_ids, context.timing_cache),
        regimen_cuis,
        variant_cuis,
        codes,
    )


def _export_bundle(
    sampled: _SampledCase, evidence: _SourceEvidence, context: _CaseBuildContext
) -> _BundleExport:
    case = sampled.case
    config = OmopExportConfig(person_id=case.person.person_id)
    try:
        bundle = export_case(case, context.vocabulary_gateway, config)
        status, reason = ExportStatus.EXPORTED, None
    except CaseExportError as exc:
        status, reason = ExportStatus.PATIENT_ONLY, str(exc)
        if case.treatment_episode is not None:
            case.treatment_episode.drug_exposures = []
            case.treatment_episode.procedures = []
        bundle = export_case(case, context.vocabulary_gateway, config)
        evidence.payloads.clear()
        evidence.drug_events.clear()
        evidence.procedure_events.clear()

    links = _event_links(sampled, evidence, bundle, status)
    return _BundleExport(bundle, status, reason, links, evidence.payloads)


def _event_links(
    sampled: _SampledCase,
    evidence: _SourceEvidence,
    bundle: Any,
    status: ExportStatus,
) -> list[dict]:
    if status is not ExportStatus.EXPORTED or not evidence.payloads:
        return []
    person_id = sampled.case.person.person_id
    links = [
        _event_link("drug_exposure", row.drug_exposure_id, person_id, event)
        for event, row in zip(evidence.drug_events, bundle.drug_exposures, strict=True)
    ]
    links.extend(
        _event_link("procedure_occurrence", row.procedure_occurrence_id, person_id, event)
        for event, row in zip(evidence.procedure_events, bundle.procedures, strict=True)
    )
    return links


def _metadata_row(
    sampled: _SampledCase,
    evidence: _SourceEvidence,
    exported: _BundleExport,
    context: _CaseBuildContext,
) -> dict:
    dates = [event["event_date"] for event in exported.payloads]
    max_cycle, end_reason = _course_end(
        exported.payloads, evidence.timing_sequences, context.max_cycles
    )
    treatment = sampled.case.treatment_episode
    return {
        "person_id": sampled.case.person.person_id,
        "seed": sampled.seed,
        "profile_id": context.runtime.profile_id,
        "routed_profile": sampled.route.tail_graph_name,
        "regimen_type": treatment.regimen_type if treatment else None,
        "schedule_status": (
            treatment.schedule_status if treatment else ScheduleStatus.NO_TREATMENT
        ),
        "schedule_reason": treatment.schedule_reason if treatment else None,
        "export_status": exported.status,
        "export_reason": exported.reason,
        "schedule_policy": f"source-defined events; repeated instructions capped at {context.max_cycles} cycles",
        "course_end_reason": end_reason,
        "max_cycle_observed": max_cycle,
        "course_start_date": str(min(dates)) if dates else None,
        "course_end_date": str(max(dates)) if dates else None,
        "source_sig_ids_json": json.dumps(evidence.sig_ids),
        "source_regimen_cuis_json": json.dumps(evidence.regimen_cuis),
        "source_variant_cuis_json": json.dumps(evidence.variant_cuis),
        "graph_sample_json": json.dumps(sampled.sample, default=str, sort_keys=True),
        "treatment_episode_json": json.dumps(
            treatment.model_dump(), default=str, sort_keys=True
        )
        if treatment
        else None,
        "regimen_concept_misses": exported.bundle.regimen_concept_misses,
    }


def _export_one_case(
    seed: int, context: _CaseBuildContext
) -> tuple[list[Any], dict, list[dict], set[int], set[str]]:
    sampled = _sample_case(seed, context)
    evidence = _source_evidence(sampled, context)
    exported = _export_bundle(sampled, evidence, context)
    rows = _bundle_rows(exported.bundle)
    concepts = set().union(*(_mapped_concept_ids(row) for row in rows))
    metadata = _metadata_row(sampled, evidence, exported, context)
    return rows, metadata, exported.event_rows, concepts, evidence.hemonc_codes


def _event_link(table: str, event_id: int, person_id: int, event: dict) -> dict:
    intent = TreatmentIntent.from_curative_flag(event.get("curative_intent"))
    return {
        "event_table": table,
        "event_id": event_id,
        "person_id": person_id,
        "event_date": str(event["event_date"]),
        "treatment_decision_index": 1,
        "protocol_id": event.get("protocol_id"),
        "intent": intent,
        "phase_id": event.get("phase_id"),
        "phase_sequence_index": event.get("phase_sequence_index"),
        "regimen_cui": event.get("regimen_cui"),
        "regimen_name": event.get("regimen_name"),
        "variant_cui": event.get("variant_cui"),
        "variant_name": event.get("variant_name"),
        "cycle_number": event.get("cycle_number"),
        "day_of_cycle": event.get("day_of_cycle"),
        "fraction_number": event.get("fraction_number"),
        "component_hemonc_cui": event.get("component_hemonc_cui"),
        "component_name": event.get("component_source_value"),
        "component_source_value": event.get("component_source_value"),
        "planned_dose": event.get("dose", event.get("fraction_dose")),
        "planned_dose_unit": event.get("dose_unit"),
        "route": event.get("route_source_value"),
        "timing_status": event.get("timing_status"),
        "source_sig_id": event.get("source_sig_id"),
        "payload_json": json.dumps(event, default=str, sort_keys=True),
    }


def _write_event_context_csv(database: Path, destination: Path) -> None:
    columns = [column.key for column in ScoopEventContext.__table__.columns]
    order = [ScoopEventContext.person_id, ScoopEventContext.event_table, ScoopEventContext.event_id]
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.connect() as connection, destination.open(
            "w", newline="", encoding="utf-8"
        ) as stream:
            writer = csv.writer(stream)
            writer.writerow(columns)
            writer.writerows(
                connection.execute(sa.select(ScoopEventContext.__table__).order_by(*order))
            )
    finally:
        engine.dispose()


def _cohort_output_paths(
    options: SyntheticCohortOptions,
) -> tuple[Path, Path, Path, Path, Path]:
    snapshot = options.hemonc_snapshot.expanduser().resolve()
    destination = options.output.expanduser().resolve()
    event_context_csv = (
        options.event_context_csv.expanduser().resolve()
        if options.event_context_csv is not None
        else destination.with_name(f"{destination.name}.event_context.csv")
    )
    if not snapshot.is_file():
        raise FileNotFoundError(f"HemOnc SQLite snapshot was not found: {snapshot}")
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite existing output: {destination}")
    if event_context_csv == destination:
        raise ValueError("The event-context CSV path must differ from the SQLite output")
    if event_context_csv.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing event-context CSV: {event_context_csv}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    event_context_csv.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_name(f".{destination.name}.partial")
    if staging.exists():
        raise FileExistsError(f"Refusing to overwrite staging database: {staging}")
    csv_staging = event_context_csv.with_name(f".{event_context_csv.name}.partial")
    if csv_staging.exists():
        raise FileExistsError(f"Refusing to overwrite staging CSV: {csv_staging}")
    return snapshot, destination, staging, event_context_csv, csv_staging


def _remove_export_outputs(paths: tuple[Path, ...]) -> None:
    for path in paths:
        if path.exists():
            path.unlink()


def export_synthetic_cohort(options: SyntheticCohortOptions) -> dict[str, Any]:
    """Build and validate a portable SQLite cohort from a routed SCOOP profile."""

    if options.count < 1:
        raise ValueError("count must be greater than zero")
    if options.seed < 0:
        raise ValueError("seed must be non-negative")
    if options.max_cycles < 1:
        raise ValueError("max_cycles must be greater than zero")
    if options.batch_size < 1:
        raise ValueError("batch_size must be greater than zero")

    snapshot, destination, staging, event_context_csv, csv_staging = (
        _cohort_output_paths(options)
    )

    from omop_alchemy.config import create_cdm_engines, get_cdm_context

    from ..config import create_hemonc_engine, get_hemonc_context

    _, hemonc_database = get_hemonc_context()
    _, cdm_database = get_cdm_context()
    vocab_connection = cdm_database.vocab_connection
    if not (
        hemonc_database.connection.name == vocab_connection.name
        or hemonc_database.connection.addresses_same_database_as(vocab_connection)
    ):
        raise RuntimeError(
            "HemOnc and OMOP vocabulary must use the same physical database; "
            "configure both schemas on the combined HemOnc/OMOP source."
        )
    hemonc_engine = create_hemonc_engine(hemonc_database)
    _, vocabulary_engine = create_cdm_engines(cdm_database, register_claims=False)
    target_engine: sa.Engine | None = None
    try:
        _generate_staging_database(
            hemonc_engine,
            vocabulary_engine,
            options,
            staging,
        )
        target_engine = sa.create_engine(f"sqlite:///{staging}")
        _finish_database(target_engine, options, snapshot)
        target_engine.dispose()
        target_engine = None
        hemonc_engine.dispose()
        vocabulary_engine.dispose()
        _write_event_context_csv(staging, csv_staging)
        staging.replace(destination)
        csv_staging.replace(event_context_csv)
        result = _summarize_database(destination)
        result["event_context_csv"] = str(event_context_csv)
        return result
    except BaseException:
        if target_engine is not None:
            target_engine.dispose()
        hemonc_engine.dispose()
        vocabulary_engine.dispose()
        _remove_export_outputs((staging, csv_staging, destination, event_context_csv))
        raise


def _generate_staging_database(
    hemonc_engine: sa.Engine,
    vocabulary_engine: sa.Engine,
    options: SyntheticCohortOptions,
    staging: Path,
) -> None:
    source = sqlite3.connect(f"file:{options.hemonc_snapshot}?mode=ro", uri=True)
    target = sqlite3.connect(staging)
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()

    root = options.profile_root or Path(__file__).resolve().parents[1]
    target_engine = create_cdm_sqlite_engine(staging)
    _create_export_tables(target_engine)
    vocabulary_gateway = DefaultVocabularyGateway(
        root,
        engine_factory=lambda: vocabulary_engine,
    )
    runtime = load_routed_profile(
        options.profile_id,
        base_dir=root,
        vocabulary_gateway=vocabulary_gateway,
    )
    context = _GenerationContext(
        hemonc_engine,
        vocabulary_engine,
        target_engine,
        runtime,
        vocabulary_gateway,
    )
    concept_ids, hemonc_codes = _write_cases(context, options)
    try:
        _copy_omop_references(
            vocabulary_engine,
            target_engine,
            concept_ids,
            hemonc_codes,
        )
    finally:
        target_engine.dispose()


def _write_cases(
    generation: _GenerationContext,
    options: SyntheticCohortOptions,
) -> tuple[set[int], set[str]]:
    metadata_rows: list[dict] = []
    event_rows: list[dict] = []
    omop_rows: list[Any] = []
    concept_ids: set[int] = set()
    hemonc_codes: set[str] = set()
    timing_cache: dict[int, str | None] = {}
    _reset_sequences()

    with Session(generation.hemonc_engine) as source_session:
        hemonc_gateway = SqlHemOncGateway(session=source_session)
        context = _CaseBuildContext(
            generation.runtime,
            hemonc_gateway,
            source_session,
            generation.vocabulary_gateway,
            options.max_cycles,
            timing_cache,
            options.reference_date,
        )
        for index in range(options.count):
            rows, metadata_row, links, concepts, codes = _export_one_case(
                options.seed + index,
                context,
            )
            omop_rows.extend(rows)
            metadata_rows.append(metadata_row)
            event_rows.extend(links)
            concept_ids.update(concepts)
            hemonc_codes.update(codes)
            if len(metadata_rows) >= options.batch_size:
                _flush_batch(
                    generation.target_engine, omop_rows, metadata_rows, event_rows
                )
                omop_rows.clear()
                metadata_rows.clear()
                event_rows.clear()
            completed = index + 1
            if options.progress_callback is not None:
                options.progress_callback(completed, options.count)
            elif completed % 1000 == 0 or completed == options.count:
                print(f"Built {completed:,}/{options.count:,} patients")
    _flush_batch(generation.target_engine, omop_rows, metadata_rows, event_rows)
    return concept_ids, hemonc_codes


def _flush_batch(
    engine: sa.Engine,
    rows: list[Any],
    metadata_rows: list[dict],
    event_rows: list[dict],
) -> None:
    _insert_rows(engine, rows)
    _persist_provenance(engine, metadata_rows, event_rows)


def _finish_database(
    target_engine: sa.Engine,
    options: SyntheticCohortOptions,
    snapshot: Path,
) -> None:
    metadata = ScoopCaseMetadata
    with Session(target_engine) as session, session.begin():
        session.add(
            ScoopGenerationRun(
                run_id=1,
                profile_id=options.profile_id,
                requested_cases=options.count,
                seed_start=options.seed,
                seed_end=options.seed + options.count - 1,
                max_cycles=options.max_cycles,
                hemonc_snapshot=str(snapshot),
                created_at=sa.func.current_timestamp(),
                reference_date=options.reference_date.isoformat(),
            )
        )
        grouping = (metadata.routed_profile, metadata.regimen_type, metadata.schedule_status)
        session.execute(
            sa.insert(ScoopDistributionCount).from_select(
                ["routed_profile", "regimen_type", "schedule_status", "patient_count"],
                sa.select(*grouping, sa.func.count())
                .group_by(*grouping)
                .order_by(*grouping),
            )
        )
    counts = _summarize_database(target_engine.url.database)
    if any(
        counts["counts"].get(table) != options.count
        for table in ("person", "condition_occurrence", "scoop_case_metadata")
    ):
        raise RuntimeError(
            "The SQLite export does not contain the requested number of patients and conditions"
        )
    if (
        counts["max_cycle_observed"] is not None
        and counts["max_cycle_observed"] > options.max_cycles
    ):
        raise RuntimeError(
            "A generated treatment course exceeded the configured cycle limit"
        )
    if counts["integrity"] != "ok" or counts["foreign_key_errors"]:
        raise RuntimeError(
            f"SQLite verification failed: integrity={counts['integrity']}, "
            f"foreign_keys={counts['foreign_key_errors']}"
        )


_SUMMARY_TABLES = (
    omop_model.Person,
    omop_model.Condition_Occurrence,
    omop_model.Measurement,
    omop_model.Observation,
    omop_model.Drug_Exposure,
    omop_model.Procedure_Occurrence,
    omop_model.Episode,
    omop_model.Episode_Event,
    omop_model.Concept,
    omop_model.Concept_Relationship,
    Sigs,
    Variants,
    Regimens,
    Drugs,
    ScoopCaseMetadata,
    ScoopHemoncEvent,
    ScoopEventContext,
    ScoopDistributionCount,
)


def _summarize_database(path: str | Path | None) -> dict[str, Any]:
    engine = sa.create_engine(
        f"sqlite:///{path}",
        execution_options={"schema_translate_map": {"primary": None, "vocab": None}},
    )
    try:
        with engine.connect() as connection:
            existing = set(sa.inspect(connection).get_table_names())
            counts = {
                model.__tablename__: connection.execute(
                    sa.select(sa.func.count()).select_from(model.__table__)
                ).scalar_one()
                for model in sorted(_SUMMARY_TABLES, key=lambda model: model.__tablename__)
                if model.__tablename__ in existing
            }
            distributions = _distribution_counts(connection)
            # SQLite's own consistency checks have no SQLAlchemy construct.
            integrity = connection.exec_driver_sql("pragma integrity_check").scalar_one()
            foreign_key_errors = len(
                connection.exec_driver_sql("pragma foreign_key_check").fetchall()
            )
    finally:
        engine.dispose()
    return {
        "path": str(path),
        "size_bytes": Path(str(path)).stat().st_size,
        "counts": counts,
        **distributions,
        "integrity": integrity,
        "foreign_key_errors": foreign_key_errors,
    }


def _grouped_counts(connection: sa.Connection, column: Any) -> list[tuple[Any, int]]:
    statement = sa.select(column, sa.func.count()).group_by(column).order_by(column)
    return [tuple(row) for row in connection.execute(statement)]


def _distribution_counts(connection: sa.Connection) -> dict[str, Any]:
    metadata = ScoopCaseMetadata
    totals = connection.execute(
        sa.select(
            sa.func.max(metadata.max_cycle_observed),
            sa.func.coalesce(sa.func.sum(metadata.regimen_concept_misses), 0),
        )
    ).one()
    return {
        "route_counts": _grouped_counts(connection, metadata.routed_profile),
        "schedule_status_counts": _grouped_counts(connection, metadata.schedule_status),
        "course_end_counts": _grouped_counts(connection, metadata.course_end_reason),
        "max_cycle_observed": totals[0],
        "regimen_concept_misses": totals[1],
    }
