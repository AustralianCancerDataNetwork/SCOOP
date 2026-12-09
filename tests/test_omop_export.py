from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scoop.export.omop import (
    OmopExportBundle,
    OmopExportConfig,
    UnmappableComponentError,
    export,
    export_case,
    export_cohort,
)
from scoop.patients.build import CaseBundle
from scoop.patients.condition_episode import Condition_Episode
from scoop.patients.condition_occurrence import Condition_Occurrence
from scoop.patients.episode_base import Episode_Event
from scoop.patients.ids import episode_id_seq
from scoop.patients.person import Person
from scoop.patients.treatment_episode import Treatment_Episode
from scoop.profiles.context import set_active_simulation_context
from scoop.profiles.manifest import load_profile
from scoop.protocols.candidates import RegimenCandidate
from scoop.schedule.rollout import (
    Component,
    ProtocolSchedule,
    RadiationAdministration,
    SystemicAdministration,
    UnresolvedScheduleError,
)
from scoop.selection.choose import SelectedProtocol, SelectedRegimen
from scoop.semantics import (
    TreatmentIntent,
    condition_occurrence_field_concept_id,
    disease_episode_concept_id,
    drug_exposure_field_concept_id,
    episode_id_field_concept_id,
    intent_concept_id,
    procedure_occurrence_field_concept_id,
    treatment_cycle_concept_id,
    treatment_regimen_concept_id,
)
from scoop.vocabulary.gateway import DefaultVocabularyGateway, FakeVocabularyGateway


def _gateway():
    return FakeVocabularyGateway(
        concepts={
            ("drug", "cisplatin"): 111,
            ("procedure", "External beam radiotherapy"): 333,
            ("procedure", "Lung resection"): 777,
            ("record_type", "drug_exposure"): 32818,
            ("record_type", "procedure_occurrence"): 32817,
            ("record_type", "measurement"): 32817,
        },
        route_concepts={"intravenous": 222},
        component_concepts={
            # HemOnc CUI 9001 -> the standard concept its "Maps to" edge reaches,
            # which must win over the ("drug", "cisplatin") name entry.
            ("drug", 9001): 444,
        },
        regimen_concepts={123: 555, 124: 556},
    )


@contextmanager
def _active_mappers():
    root = Path(__file__).resolve().parents[1] / "scoop"
    context = load_profile(
        "nsclc",
        base_dir=root,
        vocabulary_gateway=DefaultVocabularyGateway(root, engine_factory=lambda: None),
    )
    context.reference_date = date(2025, 12, 31)
    context.case_seed = 0
    context.case_rng_seed = 0
    context.case_rngs = {}
    set_active_simulation_context(context)
    try:
        yield context
    finally:
        set_active_simulation_context(None)


def _attach_disease_episode(person, condition):
    with _active_mappers():
        episode_id = episode_id_seq.next()
        condition.overarching_episode = Condition_Episode(
            person_id=person.person_id,
            condition_occurrence_id=condition.condition_occurrence_id,
            condition_occurrence=condition,
            episode_id=episode_id,
            episode_concept_id=disease_episode_concept_id(),
            episode_type_concept_id=0,
            episode_object_concept_id=condition.condition_concept_id,
            episode_start_date=condition.condition_start_date,
            episode_source_value="episode_of_care",
            episode_source_concept_id=0,
            episode_events=[
                Episode_Event(
                    episode_id=episode_id,
                    event_id=condition.condition_occurrence_id,
                    episode_event_field_concept_id=condition_occurrence_field_concept_id(),
                )
            ],
        )


def _case_with_drug_event(*, schedule_seed=None):
    person = Person(sex="female", age=65, auto_create_condition=False)
    with patch.object(
        Condition_Occurrence,
        "_create_overarching_condition_episode",
        lambda self: self,
    ):
        condition = Condition_Occurrence(
            person_id=person.person_id,
            condition_concept_id=44500984,
            condition_source_concept_id=44500984,
            condition_source_value="8070/3-C34.1",
            condition_start_date=date(2026, 1, 1),
            auto_assign_regimen=False,
        )
    condition.person = person
    person.condition = condition
    _attach_disease_episode(person, condition)
    episode = Treatment_Episode(
        person_id=person.person_id,
        condition_occurrence_id=condition.condition_occurrence_id,
        regimen_type="fixture",
        regimen_category_id="fixture",
        schedule_seed=schedule_seed,
        drug_exposures=[
            {
                "phase_id": "fixture",
                "phase_sequence_index": 1,
                "phase_type": "systemic",
                "event_date": date(2026, 1, 2),
                "drug_exposure_start_date": date(2026, 1, 2),
                "drug_source_value": "cisplatin",
                "route_source_value": "intravenous",
                "dose": 75,
                "dose_unit": "mg",
            }
        ],
    )
    return CaseBundle({}, person, condition, episode)


def test_attach_schedule_preserves_metadata_for_a_union_phase():
    union_phase_id = "ici_monotherapy_or_ici_with_chemotherapy_squamous"
    regimen = RegimenCandidate(
        name="Pembrolizumab",
        variant_cui=654,
        sigs=[SimpleNamespace(regimen_cui=321)],
        regimen="Pembrolizumab",
        components={"pembrolizumab"},
        source_phase_id="ici_monotherapy",
    )
    selected = SelectedProtocol(
        protocol_id="union_test",
        phases=(
            SelectedRegimen(
                phase_id=union_phase_id,
                regimen=regimen,
                sequence_index=4,
            ),
        ),
    )
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 2),
                component=Component(name="pembrolizumab", cui=123, drug_object=None),
                phase_id=union_phase_id,
                cycle_number=2,
                route="intravenous",
                regimen_cui=321,
                variant_cui=654,
            ),
        ),
        selected_protocol=selected,
    )
    episode = Treatment_Episode(
        person_id=1,
        condition_occurrence_id=1,
        regimen_type="union_test",
        regimen_category_id="union_test",
    )

    with _active_mappers():
        event = episode.attach_schedule(schedule).drug_exposures[0]

    assert event["phase_id"] == union_phase_id
    assert event["regimen_cui"] == 321
    assert event["regimen_name"] == "Pembrolizumab"
    assert event["variant_cui"] == 654
    assert event["curative_intent"] is False
    assert event["phase_type"] == "systemic"
    assert event["phase_sequence_index"] == 4
    from scoop.export.synthetic_cohort import _event_link

    link = _event_link("drug_exposure", 3, 1, event)
    assert link["regimen_cui"] == 321
    assert link["intent"] == "non_curative"
    assert link["phase_sequence_index"] == 4


def test_empty_schedule_exports_to_empty_bundle():
    result = export(ProtocolSchedule(), _gateway())

    assert result.drug_exposures == []
    assert result.procedures == []


def test_populated_schedule_exports_real_omop_fact_models():
    component = Component(name="cisplatin", cui=9001, drug_object=None)
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=component,
                phase_id="systemic",
                source_sig_id=7,
                dose=75,
                dose_unit="mg",
                dose_unit_cui=8,
                route="intravenous",
            ),
        )
    )

    result = export(
        schedule,
        _gateway(),
        OmopExportConfig(person_id=10, drug_type_concept_id=38000175),
    )
    row = result.drug_exposures[0]

    assert row.person_id == 10
    # Resolved through the component's HemOnc CUI, not its name.
    assert row.drug_concept_id == 444
    assert row.drug_type_concept_id == 38000175
    assert row.route_concept_id == 222
    assert row.quantity == 75
    assert row.drug_exposure_start_date == date(2026, 1, 1)


def test_drug_falls_back_to_the_name_map_when_hemonc_has_no_mapping():
    # HemOnc leaves some components unmapped (radiotherapy, BCG); those resolve
    # through the declared name map instead.
    component = Component(name="cisplatin", cui=9999, drug_object=None)
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=component,
                phase_id="systemic",
                route="intravenous",
            ),
        )
    )

    result = export(schedule, _gateway(), OmopExportConfig(person_id=10))

    assert result.drug_exposures[0].drug_concept_id == 111


def test_type_concepts_default_to_the_configured_record_type_map():
    component = Component(name="cisplatin", cui=9001, drug_object=None)
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=component,
                phase_id="systemic",
                route="intravenous",
            ),
        )
    )

    result = export(schedule, _gateway(), OmopExportConfig(person_id=10))

    assert result.drug_exposures[0].drug_type_concept_id == 32818


def test_route_ns_is_preserved_as_source_without_concept_lookup():
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=Component(name="cisplatin", cui=9001, drug_object=None),
                phase_id="systemic",
                route="NS",
            ),
        )
    )
    gateway = _gateway()
    result = export(schedule, gateway, OmopExportConfig(person_id=10))

    assert result.drug_exposures[0].route_source_value == "NS"
    assert result.drug_exposures[0].route_concept_id is None


def test_radiation_requires_procedure_type_and_maps_procedure_concept():
    component = Component(
        name="External beam radiotherapy",
        cui=9002,
        drug_object=None,
    )
    schedule = ProtocolSchedule(
        administrations=(
            RadiationAdministration(
                date=date(2026, 1, 2),
                component=component,
                phase_id="radiation",
                fraction_dose=2,
                dose_unit="Gy",
            ),
        )
    )

    # With no override the procedure type concept comes from the record_type map.
    defaulted = export(schedule, _gateway(), OmopExportConfig(person_id=10))
    assert defaulted.procedures[0].procedure_type_concept_id == 32817

    result = export(
        schedule,
        _gateway(),
        OmopExportConfig(person_id=10, procedure_type_concept_id=38000275),
    )

    assert result.procedures[0].procedure_concept_id == 333
    assert result.procedures[0].procedure_type_concept_id == 38000275
    assert result.procedures[0].procedure_date == date(2026, 1, 2)


def test_missing_record_type_configuration_is_an_error():
    component = Component(name="cisplatin", cui=9001, drug_object=None)
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=component,
                phase_id="systemic",
            ),
        )
    )
    gateway = FakeVocabularyGateway(concepts={("drug", "cisplatin"): 111})

    with pytest.raises(KeyError):
        export(schedule, gateway, OmopExportConfig(person_id=10))


def test_schedule_seed_produces_repeatable_distinct_event_id_ranges():
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=Component(name="cisplatin", cui=9001, drug_object=None),
                phase_id="systemic",
            ),
        ),
        seed=17,
    )
    first = export(schedule, _gateway(), OmopExportConfig(person_id=10))
    repeated = export(schedule, _gateway(), OmopExportConfig(person_id=10))
    another_seed = export(
        ProtocolSchedule(administrations=schedule.administrations, seed=18),
        _gateway(),
        OmopExportConfig(person_id=11),
    )

    assert first.drug_exposures[0].drug_exposure_id == 3_400_001
    assert first.drug_exposures[0].drug_exposure_id == repeated.drug_exposures[0].drug_exposure_id
    assert first.drug_exposures[0].drug_exposure_id != another_seed.drug_exposures[0].drug_exposure_id


def test_unmappable_component_is_typed_with_source_identity():
    gateway = FakeVocabularyGateway(concepts={("record_type", "drug_exposure"): 32818})
    schedule = ProtocolSchedule(
        administrations=(
            SystemicAdministration(
                date=date(2026, 1, 1),
                component=Component(name="unknown drug", cui=9999, drug_object=None),
                phase_id="systemic",
            ),
        )
    )

    from scoop.export.omop import UnmappableComponentError

    with pytest.raises(UnmappableComponentError) as exc_info:
        export(schedule, gateway, OmopExportConfig(person_id=10))

    assert exc_info.value.name == "unknown drug"
    assert exc_info.value.hemonc_cui == 9999


def test_cohort_export_records_unresolved_patient_and_continues():
    def build_case(seed):
        if seed == 0:
            raise UnresolvedScheduleError(
                sig_id=22, phase_id="platinum_doublet", reason="cycle gap"
            )
        raise UnmappableComponentError("unknown drug", 888)

    result = export_cohort(2, build_case, _gateway())

    assert len(result.bundles) == 0
    assert [rejection.seed for rejection in result.rejections] == [0, 1]
    assert result.rejections[0].reason.startswith("Unresolved schedule")
    assert result.rejections[1].component_name == "unknown drug"


def test_cohort_export_uses_case_seed_for_component_and_row_rejections(monkeypatch):
    from omop_alchemy.cdm.model import Drug_Exposure

    import scoop.export.omop as omop_export

    cases = {
        index: SimpleNamespace(
            seed=73 + index,
            treatment_episode=SimpleNamespace(
                regimen_type="fixture", schedule_seed=73 + index
            ),
        )
        for index in range(3)
    }

    def export_or_fail(case, _gateway):
        if case.seed == 73:
            raise UnmappableComponentError("unknown drug", 888)
        if case.seed == 74:
            omop_export.require_populated_columns(Drug_Exposure())
        return OmopExportBundle()

    monkeypatch.setattr(omop_export, "export_case", export_or_fail)
    result = export_cohort(3, cases.__getitem__, _gateway())

    assert len(result.bundles) == 1
    assert [rejection.seed for rejection in result.rejections] == [73, 74]
    assert result.rejections[0].component_name == "unknown drug"
    assert "Drug_Exposure" in result.rejections[1].reason
    assert result.rejections[1].component_name is None


def test_seeded_case_exports_repeat_event_ids():
    case = _case_with_drug_event(schedule_seed=73)
    with (
        _active_mappers(),
        patch.object(Person, "_collect_emitted_outputs", return_value=([], [], [], [])),
        patch.object(
            Condition_Occurrence,
            "_collect_emitted_outputs",
            return_value=([], [], [], []),
        ),
    ):
        first = export_case(case, _gateway())
        second = export_case(case, _gateway())

    assert first.drug_exposures[0].drug_exposure_id == 14_600_001
    assert second.drug_exposures[0].drug_exposure_id == 14_600_001
    assert {
        column.name: getattr(first.drug_exposures[0], column.name)
        for column in first.drug_exposures[0].__table__.columns
    } == {
        column.name: getattr(second.drug_exposures[0], column.name)
        for column in second.drug_exposures[0].__table__.columns
    }


def test_export_case_composes_patient_condition_and_treatment_rows():
    case = _case_with_drug_event()
    person = case.person

    with (
        _active_mappers(),
        patch.object(Person, "_collect_emitted_outputs", return_value=([], [], [], [])),
        patch.object(
            Condition_Occurrence,
            "_collect_emitted_outputs",
            return_value=([], [], [], []),
        ),
    ):
        result = export_case(
            case,
            _gateway(),
            OmopExportConfig(
                person_id=person.person_id,
                drug_type_concept_id=38000175,
            ),
        )

    assert result.person.person_id == person.person_id
    assert len(result.condition_occurrences) == 1
    assert len(result.drug_exposures) == 1
    assert result.drug_exposures[0].person_id == person.person_id
    assert len(result.episodes) == 3
    assert len(result.episode_events) == 2
    assert result.episode_events[-1].event_id == result.drug_exposures[0].drug_exposure_id


def test_export_case_empty_treatment_needs_no_event_configuration():
    person = Person(sex="female", age=65, auto_create_condition=False)
    with patch.object(
        Condition_Occurrence,
        "_create_overarching_condition_episode",
        lambda self: self,
    ):
        condition = Condition_Occurrence(
            person_id=person.person_id,
            condition_concept_id=44500984,
            condition_source_concept_id=44500984,
            condition_source_value="8070/3-C34.1",
            condition_start_date=date(2026, 1, 1),
            auto_assign_regimen=False,
        )
    condition.person = person
    person.condition = condition
    _attach_disease_episode(person, condition)
    episode = Treatment_Episode(
        person_id=person.person_id,
        condition_occurrence_id=condition.condition_occurrence_id,
        regimen_type="unresolved",
        regimen_category_id="unresolved",
    )

    with (
        _active_mappers(),
        patch.object(Person, "_collect_emitted_outputs", return_value=([], [], [], [])),
        patch.object(
            Condition_Occurrence,
            "_collect_emitted_outputs",
            return_value=([], [], [], []),
        ),
    ):
        result = export_case(
            CaseBundle({}, person, condition, episode),
            _gateway(),
        )

    assert result.person.person_id == person.person_id
    assert result.drug_exposures == []
    assert result.procedures == []
    assert len(result.episodes) == 1
    assert len(result.episode_events) == 1


def test_condition_episode_export_keeps_its_existing_nullable_fields():
    with _active_mappers():
        episode = Condition_Episode(
            person_id=4,
            condition_occurrence_id=12,
            episode_object_concept_id=23,
            episode_events=[
                Episode_Event(
                    episode_id=7,
                    event_id=12,
                    episode_event_field_concept_id=condition_occurrence_field_concept_id(),
                )
            ],
        )
        episode.episode_concept_id = None
        episode.episode_type_concept_id = None
        row = episode.to_omop_row()

    assert row.episode_object_concept_id == 23
    assert row.episode_concept_id is None
    assert row.episode_type_concept_id is None


def _export_payloads(drug_events=(), procedure_events=(), gateway=None):
    case = _case_with_drug_event()
    case.treatment_episode.drug_exposures = list(drug_events)
    case.treatment_episode.procedures = list(procedure_events)
    with (
        _active_mappers(),
        patch.object(Person, "_collect_emitted_outputs", return_value=([], [], [], [])),
        patch.object(
            Condition_Occurrence,
            "_collect_emitted_outputs",
            return_value=([], [], [], []),
        ),
    ):
        return export_case(case, gateway or _gateway())


def _drug_event(phase_id, phase_order, cycle, event_day, *, intent=True, cui=123):
    return {
        "phase_id": phase_id,
        "phase_sequence_index": phase_order,
        "phase_type": "systemic",
        "curative_intent": intent,
        "regimen_cui": cui,
        "cycle_number": cycle,
        "drug_exposure_start_date": date(2026, 1, event_day),
        "drug_source_value": "cisplatin",
        "route_source_value": "intravenous",
        "dose": 75,
        "dose_unit": "mg",
    }


def _rt_event(phase_id, phase_order, fraction, event_day, *, intent=True):
    return {
        "phase_id": phase_id,
        "phase_sequence_index": phase_order,
        "phase_type": "radiotherapy",
        "curative_intent": intent,
        "fraction_number": fraction,
        "procedure_date": date(2026, 1, event_day),
        "procedure_source_value": "External beam radiotherapy",
        "component_hemonc_cui": 9002,
    }


def test_single_phase_chemo_exports_regimen_cycles_and_drug_links():
    result = _export_payloads(
        [
            _drug_event("adjuvant", 1, 1, 2),
            _drug_event("adjuvant", 1, 2, 9),
        ]
    )
    root = next(row for row in result.episodes if row.episode_concept_id == disease_episode_concept_id())
    regimen = next(row for row in result.episodes if row.episode_concept_id == treatment_regimen_concept_id())
    cycles = sorted(
        (row for row in result.episodes if row.episode_concept_id == treatment_cycle_concept_id()),
        key=lambda row: row.episode_number,
    )

    assert regimen.episode_parent_id == root.episode_id
    assert regimen.episode_object_concept_id == 555
    assert regimen.episode_number is None
    assert [row.episode_number for row in cycles] == [1, 2]
    assert all(row.episode_parent_id == regimen.episode_id for row in cycles)
    assert [row.episode_start_date for row in cycles] == [date(2026, 1, 2), date(2026, 1, 9)]
    assert {link.event_id for link in result.episode_events if link.episode_id in {row.episode_id for row in cycles}} == {
        row.drug_exposure_id for row in result.drug_exposures
    }
    assert all(
        link.episode_event_field_concept_id == drug_exposure_field_concept_id()
        for link in result.episode_events
        if link.episode_id in {row.episode_id for row in cycles}
    )


def test_drug_with_missing_cycle_number_exports_first_cycle_and_link():
    result = _export_payloads([_drug_event("adjuvant", 1, None, 2)])

    cycles = [row for row in result.episodes if row.episode_concept_id == 32532]
    assert len(cycles) == 1
    cycle = cycles[0]
    assert cycle.episode_number == 1
    assert any(
        link.episode_id == cycle.episode_id
        and link.event_id == result.drug_exposures[0].drug_exposure_id
        and link.episode_event_field_concept_id == drug_exposure_field_concept_id()
        for link in result.episode_events
    )


def test_multi_phase_regimens_follow_phase_sequence_order():
    result = _export_payloads(
        [
            _drug_event("later", 2, 1, 20),
            _drug_event("earlier", 1, 1, 3),
            _drug_event("earlier", 1, 2, 9, cui=124),
        ]
    )
    regimens = [row for row in result.episodes if row.episode_concept_id == treatment_regimen_concept_id()]

    assert [row.episode_source_value for row in regimens] == [
        "earlier:123",
        "earlier:124",
        "later:123",
    ]
    assert [row.episode_start_date for row in regimens] == [
        date(2026, 1, 3),
        date(2026, 1, 9),
        date(2026, 1, 20),
    ]


def test_rt_course_fractions_and_concurrent_crt_are_siblings():
    rt_only = _export_payloads(
        procedure_events=[_rt_event("rt", 1, 1, 4), _rt_event("rt", 1, 2, 11)]
    )
    rt_course = next(row for row in rt_only.episodes if row.episode_concept_id == treatment_regimen_concept_id())
    fractions = sorted(
        (row for row in rt_only.episodes if row.episode_concept_id == treatment_cycle_concept_id()),
        key=lambda row: row.episode_number,
    )
    assert rt_course.episode_source_value == "rt:rt"
    assert [row.episode_number for row in fractions] == [1, 2]
    assert [row.episode_start_date for row in fractions] == [date(2026, 1, 4), date(2026, 1, 11)]
    assert all(row.episode_parent_id == rt_course.episode_id for row in fractions)
    assert len(rt_only.procedures) == 2
    assert {
        link.event_id
        for link in rt_only.episode_events
        if link.episode_id in {row.episode_id for row in fractions}
    } == {row.procedure_occurrence_id for row in rt_only.procedures}
    assert all(
        link.episode_event_field_concept_id == procedure_occurrence_field_concept_id()
        for link in rt_only.episode_events
        if link.episode_id in {row.episode_id for row in fractions}
    )

    concurrent = _export_payloads(
        [_drug_event("conc_crt", 1, 1, 4)],
        [_rt_event("conc_crt", 1, 1, 5)],
    )
    courses = [row for row in concurrent.episodes if row.episode_concept_id == treatment_regimen_concept_id()]
    assert {row.episode_source_value for row in courses} == {"conc_crt:123", "conc_crt:rt"}
    assert len({row.episode_parent_id for row in courses}) == 1


def test_surgery_links_to_disease_episode_without_a_surgery_episode():
    surgery = {
        "phase_id": "surgery",
        "phase_sequence_index": 2,
        "phase_type": "surgery",
        "procedure_date": date(2026, 1, 10),
        "procedure_source_value": "Lung resection",
        "component_hemonc_cui": 9003,
    }
    result = _export_payloads(
        [_drug_event("neo", 1, 1, 2), _drug_event("adj", 3, 1, 18)],
        [surgery],
    )
    root = next(row for row in result.episodes if row.episode_concept_id == disease_episode_concept_id())
    procedure = result.procedures[0]

    assert any(
        link.episode_id == root.episode_id
        and link.event_id == procedure.procedure_occurrence_id
        and link.episode_event_field_concept_id == procedure_occurrence_field_concept_id()
        for link in result.episode_events
    )
    assert len([row for row in result.episodes if row.episode_concept_id == treatment_regimen_concept_id()]) == 2
    assert len(result.measurements) == 2


def test_intent_measurements_use_runtime_intent_and_episode_field():
    result = _export_payloads(
        [
            _drug_event("curative", 1, 1, 2, intent=True),
            _drug_event("palliative", 2, 1, 8, intent=False),
            _drug_event("unspecified", 3, 1, 15, intent=None),
        ]
    )

    assert len(result.measurements) == 2
    assert {row.measurement_concept_id for row in result.measurements} == {
        intent_concept_id(TreatmentIntent.CURATIVE),
        intent_concept_id(TreatmentIntent.NON_CURATIVE),
    }
    assert all(row.measurement_type_concept_id == 32817 for row in result.measurements)
    assert all(row.meas_event_field_concept_id == episode_id_field_concept_id() for row in result.measurements)
    assert all(row.measurement_event_id is not None for row in result.measurements)
    assert {
        row.measurement_event_id for row in result.measurements
    } == {
        row.episode_id
        for row in result.episodes
        if row.episode_concept_id == treatment_regimen_concept_id()
        and row.episode_source_value in {"curative:123", "palliative:123"}
    }
    assert all(row.measurement_date in {date(2026, 1, 2), date(2026, 1, 8)} for row in result.measurements)


def test_missing_regimen_concept_uses_zero_and_counts_miss():
    result = _export_payloads([_drug_event("unmapped", 1, 1, 2, cui=987654)])
    regimen = next(row for row in result.episodes if row.episode_concept_id == treatment_regimen_concept_id())

    assert regimen.episode_object_concept_id == 0
    assert result.regimen_concept_misses == 1


def test_episode_source_value_overflow_raises_instead_of_truncating():
    with pytest.raises(ValueError, match="exceeds 50 characters"):
        _export_payloads([_drug_event("p" * 49, 1, 1, 2)])


def test_episode_types_and_parent_hierarchy_are_consistent():
    result = _export_payloads(
        [_drug_event("phase", 1, 1, 2)],
        [_rt_event("rt", 2, 1, 8)],
    )
    by_id = {row.episode_id: row for row in result.episodes}
    root = next(row for row in result.episodes if row.episode_concept_id == disease_episode_concept_id())

    assert all(row.episode_type_concept_id == 0 for row in result.episodes)
    for row in result.episodes:
        if row.episode_concept_id == treatment_regimen_concept_id():
            assert row.episode_parent_id == root.episode_id
        elif row.episode_concept_id == treatment_cycle_concept_id():
            assert by_id[row.episode_parent_id].episode_concept_id == treatment_regimen_concept_id()
