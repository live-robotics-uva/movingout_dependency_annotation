"""Observation mode names shared by rendering and replay clients."""

from typing import Literal, cast

ObservationMode = Literal["full", "partial"]


def normalize_observation_mode(value: object = None) -> ObservationMode:
    """Return a validated observation mode, defaulting to full."""
    if value is None:
        return "full"
    mode = str(value).strip().lower()
    if mode not in {"full", "partial"}:
        raise ValueError("observation must be 'full' or 'partial'")
    return cast(ObservationMode, mode)
