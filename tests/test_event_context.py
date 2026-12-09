import csv
from datetime import date
from types import SimpleNamespace

import sqlalchemy as sa

from scoop.export.provenance import ExportStatus
from scoop.export.synthetic_cohort import (
    _create_export_tables,
    _event_link,
    _event_links,
    _persist_provenance,
    _SampledCase,
    _SourceEvidence,
    _write_event_context_csv,
)


def _event_context_event(table, event_id, person_id, **extra):
    event = {
        "event_date": date(2026, 1, 2),
        "phase_id": "systemic",
        "phase_sequence_index": 2,
        "protocol_id": "fixture_protocol",
        "curative_intent": True,
        "regimen_name": "fixture regimen",
        "variant_name": "fixture variant",
        "cycle_number": 3 if table == "drug_exposure" else None,
        "day_of_cycle": 8 if table == "drug_exposure" else None,
        "fraction_number": 4 if table == "procedure_occurrence" else None,
        "component_hemonc_cui": 1234,
        "component_source_value": "cisplatin",
        "dose": 75.0,
        "dose_unit": "mg",
        "route_source_value": "intravenous",
        "source_sig_id": 90,
        "regimen_cui": 8001,
        "variant_cui": 8002,
        "timing_status": "resolved",
        **extra,
    }
    return _event_link(table, event_id, person_id, event)


def test_event_context_table_and_csv_include_drugs_and_procedures(tmp_path):
    database = tmp_path / "cohort.sqlite"
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        _create_export_tables(engine)
        rows = [
            _event_context_event("procedure_occurrence", 22, 2),
            _event_context_event("drug_exposure", 11, 1),
        ]
        _persist_provenance(engine, [], rows)
    finally:
        engine.dispose()
    csv_path = tmp_path / "event_context.csv"
    _write_event_context_csv(database, csv_path)

    with csv_path.open(newline="", encoding="utf-8") as stream:
        exported = list(csv.DictReader(stream))

    assert [(row["person_id"], row["event_table"], row["event_id"]) for row in exported] == [
        ("1", "drug_exposure", "11"),
        ("2", "procedure_occurrence", "22"),
    ]
    assert exported[0]["treatment_decision_index"] == "1"
    assert exported[0]["intent"] == "curative"
    assert exported[0]["phase_sequence_index"] == "2"
    assert exported[0]["cycle_number"] == "3"
    assert exported[0]["day_of_cycle"] == "8"
    assert exported[0]["planned_dose"] == "75.0"
    assert exported[1]["cycle_number"] == ""
    assert exported[1]["fraction_number"] == "4"


def test_unexported_patient_has_no_event_context_rows():
    sampled = _SampledCase(
        seed=0,
        route=None,
        sample={},
        case=SimpleNamespace(person=SimpleNamespace(person_id=1)),
    )
    evidence = _SourceEvidence(
        payloads=[],
        drug_events=[],
        procedure_events=[],
        sig_ids=[],
        timing_sequences=[],
        regimen_cuis=[],
        variant_cuis=[],
        hemonc_codes=set(),
    )

    assert _event_links(sampled, evidence, bundle=None, status=ExportStatus.PATIENT_ONLY) == []
