from datetime import date

import pytest
import sqlalchemy as sa
from oa_configurator.testing import isolated_test_database

from scoop.config import ScoopConfig
from scoop.export.provenance import ScoopEventContext
from scoop.export.synthetic_cohort import (
    _create_export_tables,
    _event_link,
    _persist_provenance,
)


@pytest.fixture
def pg_connection(request):
    with isolated_test_database(
        ScoopConfig,
        "test_hemonc_db",
        dialect="postgresql",
        request=request,
    ) as database:
        yield database.connection


@pytest.mark.postgres
@pytest.mark.db_dialect
def test_event_context_persists_to_postgresql(pg_connection):
    _create_export_tables(pg_connection)
    event = _event_link(
        "drug_exposure",
        11,
        1,
        {
            "event_date": date(2026, 1, 2),
            "curative_intent": False,
            "phase_id": "systemic",
            "phase_sequence_index": 1,
            "regimen_cui": 8001,
            "cycle_number": 2,
            "component_hemonc_cui": 1234,
            "component_source_value": "cisplatin",
            "dose": 75.0,
            "source_sig_id": 90,
            "timing_status": "resolved",
        },
    )

    _persist_provenance(pg_connection, [], [event])

    row = pg_connection.execute(
        sa.select(ScoopEventContext.__table__)
    ).mappings().one()
    assert row["person_id"] == 1
    assert row["event_table"] == "drug_exposure"
    assert row["event_id"] == 11
    assert row["cycle_number"] == 2
    assert row["component_name"] == "cisplatin"
