from datetime import date
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from omop_alchemy.cdm import model as omop_model

from scoop.export.omop import create_cdm_sqlite_engine
from scoop.export.provenance import (
    ExportStatus,
    ScoopCaseMetadata,
    ScoopEventContext,
    column_values,
)
from scoop.export.synthetic_cohort import (
    _BundleExport,
    _copy_omop_references,
    _create_export_tables,
    _event_link,
    _metadata_row,
    _persist_provenance,
    _SampledCase,
    _SourceEvidence,
    _summarize_database,
)
from scoop.schedule.bridge import ScheduleStatus

_VALID = {"valid_start_date": date(2000, 1, 1), "valid_end_date": date(2099, 12, 31)}


def _drug_event():
    return {
        "event_date": date(2026, 1, 2),
        "phase_id": "systemic",
        "phase_sequence_index": 1,
        "curative_intent": False,
        "regimen_cui": 8001,
        "variant_cui": 8002,
        "cycle_number": 2,
        "component_hemonc_cui": 1234,
        "component_source_value": "cisplatin",
        "dose": 75.0,
        "source_sig_id": 90,
        "timing_status": "resolved",
    }


def test_case_provenance_persists_and_summarizes(tmp_path):
    path = tmp_path / "cohort.sqlite"
    engine = create_cdm_sqlite_engine(path)
    _create_export_tables(engine)
    event = _drug_event()
    treatment = SimpleNamespace(
        regimen_type="fixture",
        schedule_status=ScheduleStatus.SCHEDULED,
        schedule_reason=None,
        model_dump=lambda: {"regimen_type": "fixture"},
    )
    sampled = _SampledCase(
        seed=5,
        route=SimpleNamespace(tail_graph_name="tail"),
        sample={"node": "value"},
        case=SimpleNamespace(
            person=SimpleNamespace(person_id=1), treatment_episode=treatment
        ),
    )
    evidence = _SourceEvidence([event], [event], [], [90], ["(+1)"], [8001], [8002], {"1234"})
    exported = _BundleExport(
        bundle=SimpleNamespace(regimen_concept_misses=2),
        status=ExportStatus.EXPORTED,
        reason=None,
        event_rows=[_event_link("drug_exposure", 11, 1, event)],
        payloads=[event],
    )
    context = SimpleNamespace(runtime=SimpleNamespace(profile_id="nsclc"), max_cycles=35)

    _persist_provenance(
        engine, [_metadata_row(sampled, evidence, exported, context)], exported.event_rows
    )
    with engine.connect() as connection:
        event_cycle = connection.scalar(sa.select(ScoopEventContext.cycle_number))
    engine.dispose()
    summary = _summarize_database(path)

    assert summary["counts"]["scoop_case_metadata"] == 1
    assert summary["counts"]["scoop_event_context"] == 1
    assert summary["regimen_concept_misses"] == 2
    assert summary["schedule_status_counts"] == [("scheduled", 1)]
    assert summary["course_end_counts"] == [("sampled_repeat_stop", 1)]
    assert event_cycle == 2


def test_provenance_rows_must_supply_every_column():
    with pytest.raises(KeyError, match="regimen_concept_misses"):
        column_values(ScoopCaseMetadata, {"person_id": 1})


def _concept(concept_id, code, vocabulary_id="Meta", concept_class_id="Meta"):
    return {
        "concept_id": concept_id,
        "concept_name": f"concept {concept_id}",
        "domain_id": "Meta",
        "vocabulary_id": vocabulary_id,
        "concept_class_id": concept_class_id,
        "concept_code": code,
        **_VALID,
    }


def _seed_source_vocabulary(engine):
    rows = {
        omop_model.Concept: [
            _concept(0, "0"),
            _concept(500, "9001", "HemOnc", "Component"),
            _concept(600, "600", "RxNorm", "Ingredient"),
            _concept(700, "700", "RxNorm", "Ingredient"),
            *(_concept(concept_id, str(concept_id)) for concept_id in range(100, 107)),
        ],
        omop_model.Vocabulary: [
            {"vocabulary_id": "HemOnc", "vocabulary_name": "HemOnc", "vocabulary_concept_id": 100},
            {"vocabulary_id": "RxNorm", "vocabulary_name": "RxNorm", "vocabulary_concept_id": 101},
            {"vocabulary_id": "Meta", "vocabulary_name": "Meta", "vocabulary_concept_id": 102},
        ],
        omop_model.Domain: [
            {"domain_id": "Meta", "domain_name": "Meta", "domain_concept_id": 103},
        ],
        omop_model.Concept_Class: [
            {"concept_class_id": cls, "concept_class_name": cls, "concept_class_concept_id": 104}
            for cls in ("Meta", "Component", "Ingredient")
        ],
        omop_model.Relationship: [
            {
                "relationship_id": "Maps to",
                "relationship_name": "Maps to",
                "is_hierarchical": "0",
                "defines_ancestry": "0",
                "reverse_relationship_id": "Mapped from",
                "relationship_concept_id": 105,
            },
            {
                "relationship_id": "Mapped from",
                "relationship_name": "Mapped from",
                "is_hierarchical": "0",
                "defines_ancestry": "0",
                "reverse_relationship_id": "Maps to",
                "relationship_concept_id": 106,
            },
        ],
        omop_model.Concept_Relationship: [
            {"concept_id_1": 500, "concept_id_2": 600, "relationship_id": "Maps to", **_VALID},
        ],
    }
    with engine.begin() as connection:
        for model, values in rows.items():
            connection.execute(sa.insert(model.__table__), values)


def test_vocabulary_copy_closes_over_referenced_metadata(tmp_path):
    source = create_cdm_sqlite_engine(tmp_path / "source.sqlite")
    target = create_cdm_sqlite_engine(tmp_path / "target.sqlite")
    _seed_source_vocabulary(source)

    _copy_omop_references(source, target, {700}, {"9001"})

    with target.connect() as connection:
        concepts = set(connection.scalars(sa.select(omop_model.Concept.concept_id)))
        vocabularies = set(connection.scalars(sa.select(omop_model.Vocabulary.vocabulary_id)))
        relationships = set(
            connection.scalars(sa.select(omop_model.Relationship.relationship_id))
        )
        maps_to = connection.execute(
            sa.select(
                omop_model.Concept_Relationship.concept_id_1,
                omop_model.Concept_Relationship.concept_id_2,
            )
        ).all()
    source.dispose()
    target.dispose()

    assert {0, 500, 600, 700} <= concepts
    assert {100, 101, 102, 103, 104, 105, 106} <= concepts
    assert vocabularies == {"HemOnc", "RxNorm", "Meta"}
    assert relationships == {"Maps to", "Mapped from"}
    assert maps_to == [(500, 600)]


def test_vocabulary_copy_rejects_missing_source_concepts(tmp_path):
    source = create_cdm_sqlite_engine(tmp_path / "source.sqlite")
    target = create_cdm_sqlite_engine(tmp_path / "target.sqlite")
    _seed_source_vocabulary(source)

    with pytest.raises(RuntimeError, match="missing concepts"):
        _copy_omop_references(source, target, {999}, set())
    source.dispose()
    target.dispose()
