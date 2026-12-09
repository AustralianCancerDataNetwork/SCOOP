"""Event payloads derived from a dated protocol schedule."""

from __future__ import annotations

from typing import Any

from ..protocols.spec import RegistrySpec
from .modality import Modality
from .rollout import (
    Administration,
    ProtocolSchedule,
    RadiationAdministration,
    SystemicAdministration,
)


def _phase_metadata(
    schedule: ProtocolSchedule,
    registry: RegistrySpec | None,
) -> dict[str, dict[str, Any]]:
    selected_protocol = schedule.selected_protocol
    if selected_protocol is None:
        return {}
    metadata = {}
    for index, selected in enumerate(selected_protocol.phases, start=1):
        source_phase_id = selected.regimen.source_phase_id or selected.phase_id
        phase_spec = (
            registry.source_phases.get(source_phase_id) if registry is not None else None
        )
        metadata[selected.phase_id] = {
            "protocol_id": selected_protocol.protocol_id,
            "phase_sequence_index": selected.sequence_index or index,
            "curative_intent": (
                phase_spec.curative_intent if phase_spec is not None else None
            ),
            "regimen_name": selected.regimen.regimen,
            "variant_name": selected.regimen.variant,
        }
    return metadata


def _common_payload(
    administration: Administration,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    # component.cui is a HemOnc CUI that the exporter maps; it never fills a *_concept_id column.
    return {
        **metadata,
        "phase_id": administration.phase_id,
        "event_date": administration.date,
        "source_sig_id": administration.source_sig_id,
        "regimen_cui": administration.regimen_cui,
        "variant_cui": administration.variant_cui,
        "timing_status": administration.timing_status,
        "elapsed_day": administration.elapsed_day,
        "day_of_cycle": administration.day_of_cycle,
        "component_hemonc_cui": administration.component.cui,
        "component_source_value": administration.component.name,
    }


def schedule_event_payloads(
    schedule: ProtocolSchedule,
    registry: RegistrySpec | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return drug and procedure event payloads for every scheduled administration."""

    metadata = _phase_metadata(schedule, registry)
    drug_exposures: list[dict[str, Any]] = []
    procedures: list[dict[str, Any]] = []
    for administration in schedule.administrations:
        common = _common_payload(
            administration, metadata.get(administration.phase_id, {})
        )
        if isinstance(administration, SystemicAdministration):
            drug_exposures.append(
                {
                    **common,
                    "phase_type": Modality.SYSTEMIC,
                    "drug_source_value": administration.component.name,
                    "drug_exposure_start_date": administration.date,
                    "dose": administration.dose,
                    "dose_unit": administration.dose_unit,
                    "route_source_value": administration.route,
                    "route_group": administration.route_group,
                    "cycle_number": administration.cycle_number,
                }
            )
        elif isinstance(administration, RadiationAdministration):
            procedures.append(
                {
                    **common,
                    "phase_type": Modality.RADIOTHERAPY,
                    "procedure_source_value": administration.component.name,
                    "procedure_date": administration.date,
                    "fraction_number": administration.fraction_number,
                    "fraction_dose": administration.fraction_dose,
                    "dose_unit": administration.dose_unit,
                    "technique": administration.technique,
                }
            )
        else:
            raise TypeError(
                "ProtocolSchedule contains an unsupported administration: "
                f"{type(administration).__name__}"
            )
    return drug_exposures, procedures
