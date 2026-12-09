from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import Any

import sqlalchemy as sa

from ..patients.ids import drug_exposure_id_seq, procedure_occurrence_id_seq
from ..schedule.modality import Modality
from ..schedule.payloads import schedule_event_payloads
from ..schedule.rollout import ProtocolSchedule, UnresolvedScheduleError
from ..semantics import (
    TreatmentIntent,
    disease_episode_concept_id,
    drug_exposure_field_concept_id,
    episode_id_field_concept_id,
    intent_concept_id,
    procedure_occurrence_field_concept_id,
    treatment_cycle_concept_id,
    treatment_regimen_concept_id,
)
from ..vocabulary.gateway import VocabularyGateway

_EVENT_IDS_PER_SEED = 100_000


def as_datetime(value: date | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time.min)


def create_cdm_sqlite_engine(path: Any) -> sa.Engine:
    """Create a SQLite engine for path with every OMOP CDM and vocabulary table."""

    from omop_alchemy.cdm import model  # noqa: F401
    from orm_loader.helpers import Base

    engine = sa.create_engine(
        f"sqlite:///{path}",
        execution_options={
            "schema_translate_map": {"primary": None, "vocab": None, "results": None}
        },
    )
    tables = list(dict.fromkeys(
        mapper.local_table
        for mapper in Base.registry.mappers
        if mapper.class_.__module__.startswith("omop_alchemy.")
    ))
    Base.metadata.create_all(engine, tables=tables)
    return engine


class CaseExportError(Exception):
    """A case whose treatment events cannot be exported to OMOP."""


class UnresolvedAdministrationError(CaseExportError, ValueError):
    """A treatment event has no resolved calendar date."""


class IncompleteRowError(CaseExportError, ValueError):
    """An OMOP row is missing a required column."""


def require_populated_columns[OmopRow](row: OmopRow) -> OmopRow:
    """Raise if any NOT-NULL column on this ORM row is unset.

    Reads the requirement straight off the row's own mapper, so it stays in
    sync automatically as the CDM schema changes. Returns the row unchanged,
    so a `to_omop_row()` can wrap its return value with this.
    """

    mapper = sa.inspect(row).mapper
    missing = [
        column.name
        for column in mapper.columns
        if not column.nullable and getattr(row, column.name, None) is None
    ]
    if missing:
        raise IncompleteRowError(
            f"{type(row).__name__} row is missing required (NOT NULL) "
            f"column(s): {', '.join(missing)}. Check the profile and "
            "vocabulary configuration that produced this case."
        )
    return row


@dataclass
class OmopExportBundle:
    person: Any | None = None
    condition_occurrences: list[Any] = field(default_factory=list)
    episodes: list[Any] = field(default_factory=list)
    episode_events: list[Any] = field(default_factory=list)
    measurements: list[Any] = field(default_factory=list)
    observations: list[Any] = field(default_factory=list)
    drug_exposures: list[Any] = field(default_factory=list)
    procedures: list[Any] = field(default_factory=list)
    regimen_concept_misses: int = 0

    def merge(self, other: OmopExportBundle) -> OmopExportBundle:
        if self.person is None:
            self.person = other.person
        self.condition_occurrences.extend(other.condition_occurrences)
        self.episodes.extend(other.episodes)
        self.episode_events.extend(other.episode_events)
        self.measurements.extend(other.measurements)
        self.observations.extend(other.observations)
        self.drug_exposures.extend(other.drug_exposures)
        self.procedures.extend(other.procedures)
        self.regimen_concept_misses += other.regimen_concept_misses
        return self


@dataclass(frozen=True)
class ExportRejection:
    case_index: int
    seed: int
    regimen: str | None
    reason: str
    component_name: str | None = None
    hemonc_cui: int | None = None


@dataclass
class CohortExportResult:
    bundles: list[OmopExportBundle] = field(default_factory=list)
    rejections: list[ExportRejection] = field(default_factory=list)

    @property
    def regimen_concept_misses(self) -> int:
        return sum(bundle.regimen_concept_misses for bundle in self.bundles)


def export_cohort(
    count: int,
    build_case: Callable[[int], Any],
    gateway: VocabularyGateway,
) -> CohortExportResult:
    """Build and export seeded cases, retaining per-case schedule and mapping failures."""

    if count < 0:
        raise ValueError("count must be non-negative")
    result = CohortExportResult()
    for case_index in range(count):
        case = None
        regimen = None
        try:
            case = build_case(case_index)
            regimen = getattr(case.treatment_episode, "regimen_type", None)
            result.bundles.append(export_case(case, gateway))
        except UnresolvedScheduleError as exc:
            result.rejections.append(
                ExportRejection(
                    case_index,
                    exc.case_seed if exc.case_seed is not None else case_index,
                    exc.regimen or regimen,
                    str(exc),
                )
            )
        except CaseExportError as exc:
            treatment = getattr(case, "treatment_episode", None)
            case_seed = getattr(treatment, "schedule_seed", None)
            if case_seed is None:
                case_seed = getattr(case, "seed", case_index)
            result.rejections.append(
                ExportRejection(
                    case_index,
                    case_seed,
                    regimen,
                    str(exc),
                    component_name=getattr(exc, "name", None),
                    hemonc_cui=getattr(exc, "hemonc_cui", None),
                )
            )
    return result


# Drugs without a cycle number form one cycle, because constructs needs a cycle per regimen.
CONTINUATION_CYCLE_NUMBER = 1
_MAX_EPISODE_SOURCE_VALUE = 50


@dataclass(frozen=True)
class _LinkedEvent:
    payload: dict[str, Any]
    event_id: int
    field_concept_id: int
    start_date: date
    end_date: date
    concept_id: int


@dataclass(frozen=True, order=True)
class _TreatmentGroupKey:
    phase_sequence_index: int
    phase_id: str
    modality: Modality
    regimen_cui: int


def _required(payload: dict[str, Any], key: str) -> Any:
    value = payload.get(key)
    if value is None:
        raise ValueError(f"Treatment event payload is missing {key!r}.")
    return value


def _event_span(events: list[_LinkedEvent]) -> tuple[date, date]:
    """Earliest start and latest end over the given events."""

    return min(event.start_date for event in events), max(event.end_date for event in events)


def _linked_drug_events(payloads: list[dict[str, Any]], rows: list[Any]) -> list[_LinkedEvent]:
    return [
        _LinkedEvent(
            payload=payload,
            event_id=row.drug_exposure_id,
            field_concept_id=drug_exposure_field_concept_id(),
            start_date=row.drug_exposure_start_date,
            end_date=row.drug_exposure_end_date or row.drug_exposure_start_date,
            concept_id=row.drug_concept_id,
        )
        for payload, row in zip(payloads, rows, strict=True)
    ]


def _linked_procedure_events(payloads: list[dict[str, Any]], rows: list[Any]) -> list[_LinkedEvent]:
    return [
        _LinkedEvent(
            payload=payload,
            event_id=row.procedure_occurrence_id,
            field_concept_id=procedure_occurrence_field_concept_id(),
            start_date=row.procedure_date,
            end_date=row.procedure_date,
            concept_id=row.procedure_concept_id,
        )
        for payload, row in zip(payloads, rows, strict=True)
    ]


def _group_key(event: _LinkedEvent, modality: Modality) -> _TreatmentGroupKey:
    payload = event.payload
    return _TreatmentGroupKey(
        phase_sequence_index=int(_required(payload, "phase_sequence_index")),
        phase_id=str(_required(payload, "phase_id")),
        modality=modality,
        regimen_cui=int(payload.get("regimen_cui") or 0)
        if modality is Modality.SYSTEMIC
        else 0,
    )


def _child_number(event: _LinkedEvent, modality: Modality) -> int:
    if modality is Modality.RADIOTHERAPY:
        return int(_required(event.payload, "fraction_number"))
    cycle_number = event.payload.get("cycle_number")
    return CONTINUATION_CYCLE_NUMBER if cycle_number is None else int(cycle_number)


def _episode_source_value(key: _TreatmentGroupKey) -> str:
    suffix = "rt" if key.modality is Modality.RADIOTHERAPY else str(key.regimen_cui)
    value = f"{key.phase_id}:{suffix}"
    if len(value) > _MAX_EPISODE_SOURCE_VALUE:
        raise ValueError(
            f"Episode source value exceeds {_MAX_EPISODE_SOURCE_VALUE} characters: {value!r}"
        )
    return value


def _group_treatment_events(
    drug_events: list[_LinkedEvent],
    procedure_events: list[_LinkedEvent],
) -> tuple[dict[_TreatmentGroupKey, list[_LinkedEvent]], list[_LinkedEvent]]:
    """Group events into regimens and RT courses, returning surgery events apart."""

    groups: dict[_TreatmentGroupKey, list[_LinkedEvent]] = {}
    surgeries: list[_LinkedEvent] = []
    for event in drug_events:
        groups.setdefault(_group_key(event, Modality.SYSTEMIC), []).append(event)
    for event in procedure_events:
        modality = Modality(_required(event.payload, "phase_type"))
        if modality is Modality.SURGERY:
            surgeries.append(event)
        elif modality is Modality.RADIOTHERAPY:
            groups.setdefault(_group_key(event, modality), []).append(event)
        else:
            raise ValueError(f"Procedure event has unsupported phase type {modality!r}.")
    return groups, surgeries


def _children(
    key: _TreatmentGroupKey, events: list[_LinkedEvent]
) -> list[tuple[int, list[_LinkedEvent]]]:
    children: dict[int, list[_LinkedEvent]] = {}
    for event in events:
        children.setdefault(_child_number(event, key.modality), []).append(event)
    return sorted(children.items())


def _episode_event_row(episode_id: int, event: _LinkedEvent) -> Any:
    from ..patients.episode_base import Episode_Event

    return require_populated_columns(
        Episode_Event(
            episode_id=episode_id,
            event_id=event.event_id,
            episode_event_field_concept_id=event.field_concept_id,
        ).to_omop_row()
    )


@dataclass
class _EpisodeWriter:
    """Accumulates treatment episode, link and intent rows for one patient."""

    person_id: int
    gateway: VocabularyGateway
    config: OmopExportConfig
    result: OmopExportBundle = field(default_factory=OmopExportBundle)
    _measurement_type: int | None = None

    def object_concept_id(self, key: _TreatmentGroupKey, events: list[_LinkedEvent]) -> int:
        if key.modality is Modality.RADIOTHERAPY:
            return events[0].concept_id
        resolved = (
            self.gateway.resolve_regimen_concept(key.regimen_cui) if key.regimen_cui else None
        )
        if resolved is None:
            self.result.regimen_concept_misses += 1
            return 0
        return resolved

    def episode(
        self,
        *,
        concept_id: int,
        parent_id: int,
        object_concept_id: int,
        source_value: str,
        number: int | None,
        events: list[_LinkedEvent],
    ) -> int:
        from ..patients.ids import episode_id_seq
        from ..patients.treatment_episode import TreatmentEpisodeRecord

        episode_id = episode_id_seq.next()
        start_date, end_date = _event_span(events)
        row = TreatmentEpisodeRecord(
            person_id=self.person_id,
            episode_id=episode_id,
            episode_parent_id=parent_id,
            episode_object_concept_id=object_concept_id,
            episode_concept_id=concept_id,
            episode_type_concept_id=0,
            episode_number=number,
            episode_source_value=source_value,
            episode_start_date=start_date,
            episode_end_date=end_date,
        ).to_omop_row()
        self.result.episodes.append(require_populated_columns(row))
        return episode_id

    def link(self, episode_id: int, events: list[_LinkedEvent]) -> None:
        self.result.episode_events.extend(
            _episode_event_row(episode_id, event) for event in events
        )

    def intent(self, episode_id: int, events: list[_LinkedEvent]) -> None:
        from ..patients.measurement import Measurement

        intent = TreatmentIntent.from_curative_flag(events[0].payload.get("curative_intent"))
        if intent is None:
            return
        if self._measurement_type is None:
            self._measurement_type = _record_type_concept_id(
                self.config, self.gateway, event_table="measurement"
            )
        self.result.measurements.append(
            Measurement(
                person_id=self.person_id,
                measurement_concept_id=intent_concept_id(intent),
                measurement_date=_event_span(events)[0],
                measurement_type_concept_id=self._measurement_type,
                measurement_event_id=episode_id,
                meas_event_field_concept_id=episode_id_field_concept_id(),
            ).to_omop_row()
        )

    def regimen(self, key: _TreatmentGroupKey, events: list[_LinkedEvent], parent_id: int) -> None:
        object_concept_id = self.object_concept_id(key, events)
        source_value = _episode_source_value(key)
        regimen_id = self.episode(
            concept_id=treatment_regimen_concept_id(),
            parent_id=parent_id,
            object_concept_id=object_concept_id,
            source_value=source_value,
            number=None,
            events=events,
        )
        for number, child_events in _children(key, events):
            cycle_id = self.episode(
                concept_id=treatment_cycle_concept_id(),
                parent_id=regimen_id,
                object_concept_id=object_concept_id,
                source_value=source_value,
                number=number,
                events=child_events,
            )
            self.link(cycle_id, child_events)
        self.intent(regimen_id, events)


def _treatment_episode_rows(
    payloads: tuple[list[dict[str, Any]], list[dict[str, Any]]],
    event_bundle: OmopExportBundle,
    writer: _EpisodeWriter,
    disease_episode_id: int,
) -> OmopExportBundle:
    """Build regimen, cycle, RT course and fraction episodes under the Disease Episode."""

    drug_payloads, procedure_payloads = payloads
    groups, surgeries = _group_treatment_events(
        _linked_drug_events(drug_payloads, event_bundle.drug_exposures),
        _linked_procedure_events(procedure_payloads, event_bundle.procedures),
    )
    writer.link(disease_episode_id, surgeries)
    for key in sorted(groups):
        writer.regimen(key, groups[key], disease_episode_id)
    return writer.result


# concept_maps.yaml domain holding one provenance concept per CDM event table.
RECORD_TYPE_DOMAIN = "record_type"

# CDM event table -> the OmopExportConfig field that overrides its type concept.
_TYPE_CONCEPT_OVERRIDES = {
    "drug_exposure": "drug_type_concept_id",
    "procedure_occurrence": "procedure_type_concept_id",
}


@dataclass(frozen=True)
class OmopExportConfig:
    """Identifiers required to create standalone synthetic OMOP fact rows.

    The two type concepts are left unset by default and resolved from the
    profile's ``record_type`` concept map at export time, so provenance is a
    configuration decision rather than something every caller has to restate.
    Setting either here overrides the configured value for this export.
    """

    person_id: int
    drug_type_concept_id: int | None = None
    procedure_type_concept_id: int | None = None
    first_drug_exposure_id: int | None = None
    first_procedure_occurrence_id: int | None = None

    def __post_init__(self) -> None:
        if self.person_id < 1:
            raise ValueError("person_id must be positive")
        if (
            self.first_drug_exposure_id is not None
            and self.first_drug_exposure_id < 1
        ):
            raise ValueError("first_drug_exposure_id must be positive")
        if (
            self.first_procedure_occurrence_id is not None
            and self.first_procedure_occurrence_id < 1
        ):
            raise ValueError("first_procedure_occurrence_id must be positive")


class UnmappableComponentError(CaseExportError, LookupError):
    def __init__(self, name: str, hemonc_cui: int | None):
        self.name = name
        self.hemonc_cui = hemonc_cui
        super().__init__(f"Cannot map component {name!r} (HemOnc CUI {hemonc_cui})")


def _resolve_component(
    gateway: VocabularyGateway,
    domain: str,
    name: str,
    cui: int | None,
) -> int:
    try:
        return gateway.resolve_component_concept(domain, name, cui)
    except LookupError as exc:
        raise UnmappableComponentError(name, cui) from exc


def _next_id(first: int | None, offset: int, sequence: Any) -> int:
    return first + offset if first is not None else sequence.next()


def _seeded_event_id_start(seed: int) -> int:
    encoded_seed = seed * 2 if seed >= 0 else -seed * 2 - 1
    start = encoded_seed * _EVENT_IDS_PER_SEED + 1
    if start + _EVENT_IDS_PER_SEED > 2_147_483_647:
        raise ValueError("case seed is too large for deterministic OMOP event IDs")
    return start


def _seed_event_ids(config: OmopExportConfig, seed: int | None) -> OmopExportConfig:
    if seed is None:
        return config
    start = _seeded_event_id_start(seed)
    return replace(
        config,
        first_drug_exposure_id=config.first_drug_exposure_id or start,
        first_procedure_occurrence_id=config.first_procedure_occurrence_id or start,
    )


def _record_type_concept_id(
    config: OmopExportConfig,
    gateway: VocabularyGateway,
    *,
    event_table: str,
) -> int:
    """The *_type_concept_id for one event table, from config or the mapper."""

    override_field = _TYPE_CONCEPT_OVERRIDES.get(event_table)
    override = getattr(config, override_field) if override_field else None
    if override:
        return int(override)

    resolved = gateway.resolve_concept(RECORD_TYPE_DOMAIN, event_table)
    if not resolved:
        raise ValueError(
            f"No type concept for {event_table} rows: set it on OmopExportConfig "
            f"or add a '{RECORD_TYPE_DOMAIN}.{event_table}' entry to the "
            "profile's concept map."
        )
    return int(resolved)


def _drug_exposure_row(
    event: dict[str, Any],
    offset: int,
    type_concept_id: int,
    gateway: VocabularyGateway,
    config: OmopExportConfig,
) -> Any:
    from omop_alchemy.cdm import model as omop_model

    start_date = event["drug_exposure_start_date"]
    route = event.get("route_source_value")
    return require_populated_columns(
        omop_model.Drug_Exposure(
            drug_exposure_id=_next_id(
                config.first_drug_exposure_id, offset, drug_exposure_id_seq
            ),
            person_id=config.person_id,
            drug_exposure_start_date=start_date,
            drug_exposure_end_date=start_date,
            drug_exposure_start_datetime=as_datetime(start_date),
            drug_exposure_end_datetime=as_datetime(start_date),
            drug_concept_id=_resolve_component(
                gateway,
                "drug",
                event["drug_source_value"],
                event.get("component_hemonc_cui"),
            ),
            drug_type_concept_id=type_concept_id,
            route_concept_id=gateway.resolve_route_concept(route),
            drug_source_value=event["drug_source_value"],
            route_source_value=route,
            dose_unit_source_value=event.get("dose_unit"),
            quantity=event.get("dose"),
        )
    )


def _procedure_occurrence_row(
    event: dict[str, Any],
    offset: int,
    type_concept_id: int,
    gateway: VocabularyGateway,
    config: OmopExportConfig,
) -> Any:
    from omop_alchemy.cdm import model as omop_model

    procedure_date = event["procedure_date"]
    return require_populated_columns(
        omop_model.Procedure_Occurrence(
            procedure_occurrence_id=_next_id(
                config.first_procedure_occurrence_id,
                offset,
                procedure_occurrence_id_seq,
            ),
            person_id=config.person_id,
            procedure_concept_id=_resolve_component(
                gateway,
                "procedure",
                event["procedure_source_value"],
                event.get("component_hemonc_cui"),
            ),
            procedure_date=procedure_date,
            procedure_datetime=as_datetime(procedure_date),
            procedure_type_concept_id=type_concept_id,
            procedure_source_value=event["procedure_source_value"],
        )
    )


def export(
    schedule: ProtocolSchedule,
    gateway: VocabularyGateway,
    config: OmopExportConfig | None = None,
) -> OmopExportBundle:
    """Export schedule administrations into OMOP clinical fact models."""

    if not isinstance(schedule, ProtocolSchedule):
        raise TypeError("export() requires a ProtocolSchedule")
    if not schedule.administrations:
        return OmopExportBundle()
    if config is None:
        raise ValueError(
            "config is required when exporting populated schedules; provide "
            "person and OMOP type concept identifiers"
        )
    config = _seed_event_ids(config, schedule.seed)
    drug_events, procedure_events = schedule_event_payloads(schedule)
    return _export_event_payloads(
        drug_events, procedure_events, gateway=gateway, config=config
    )


def _disease_episode_id(bundle: OmopExportBundle) -> int:
    for row in bundle.episodes:
        if row.episode_concept_id == disease_episode_concept_id():
            return row.episode_id
    raise ValueError("Treatment episodes require the patient's Disease Episode.")


def export_case(
    case: Any,
    gateway: VocabularyGateway,
    config: OmopExportConfig | None = None,
) -> OmopExportBundle:
    """Compose patient, condition, episode, and treatment rows for one case."""

    if not hasattr(case, "person") or not hasattr(case, "condition_occurrence"):
        raise TypeError(
            "export_case() requires a CaseBundle-like object with person and "
            "condition_occurrence"
        )
    person = case.person
    condition = case.condition_occurrence
    # TODO(vocabulary-mappers): case-level clinical-field serialization still
    # relies on the active profile mapper context. Do not add fallback concept
    # IDs here; callers must install profile-scoped mappers or inject an
    # explicit export gateway.
    bundle = person.to_omop_bundle(include_related=True)
    treatment_episode = case.treatment_episode
    if treatment_episode is None:
        return bundle
    if treatment_episode.person_id != person.person_id:
        raise ValueError("treatment episode person_id does not match the case person")
    if treatment_episode.condition_occurrence_id != condition.condition_occurrence_id:
        raise ValueError(
            "treatment episode condition_occurrence_id does not match the case"
        )

    drug_events, procedure_events = treatment_episode.roll_events()
    if not drug_events and not procedure_events:
        return bundle
    if config is None:
        config = OmopExportConfig(person_id=person.person_id)
    config = _seed_event_ids(
        config, getattr(treatment_episode, "schedule_seed", None)
    )
    if config.person_id != person.person_id:
        raise ValueError(
            "export configuration person_id does not match the case person"
        )
    event_bundle = _export_event_payloads(
        drug_events,
        procedure_events,
        gateway=gateway,
        config=config,
    )
    bundle.merge(event_bundle)
    bundle.merge(
        _treatment_episode_rows(
            (drug_events, procedure_events),
            event_bundle,
            _EpisodeWriter(treatment_episode.person_id, gateway, config),
            _disease_episode_id(bundle),
        )
    )
    return bundle


def _export_event_payloads(
    drug_events: list[dict[str, Any]],
    procedure_events: list[dict[str, Any]],
    *,
    gateway: VocabularyGateway,
    config: OmopExportConfig,
) -> OmopExportBundle:
    for event in [*drug_events, *procedure_events]:
        timing_status = event.get("timing_status") or ""
        if timing_status.startswith("unresolved:"):
            raise UnresolvedAdministrationError(
                f"Cannot export unresolved administration for sig "
                f"{event.get('source_sig_id')}: {timing_status}"
            )

    drug_type_concept_id = (
        _record_type_concept_id(config, gateway, event_table="drug_exposure")
        if drug_events
        else None
    )
    procedure_type_concept_id = (
        _record_type_concept_id(config, gateway, event_table="procedure_occurrence")
        if procedure_events
        else None
    )

    return OmopExportBundle(
        drug_exposures=[
            _drug_exposure_row(event, offset, drug_type_concept_id, gateway, config)
            for offset, event in enumerate(drug_events)
        ],
        procedures=[
            _procedure_occurrence_row(
                event, offset, procedure_type_concept_id, gateway, config
            )
            for offset, event in enumerate(procedure_events)
        ],
    )
