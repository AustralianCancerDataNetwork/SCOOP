from enum import StrEnum


class Modality(StrEnum):
    """Delivery modality of a treatment phase or event."""

    SYSTEMIC = "systemic"
    RADIOTHERAPY = "radiotherapy"
    SURGERY = "surgery"
