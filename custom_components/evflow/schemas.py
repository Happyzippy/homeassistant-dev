"""Typed attribute contracts shared between EV Flow sensors.

Each sensor publishes a well-defined set of extra state attributes; downstream
sensors read them through the public state machine (hass.states.get) rather
than reaching into sibling objects' private attributes.
"""

from __future__ import annotations

from typing import TypedDict


class ForecastAttributes(TypedDict, total=False):
    """Attributes published by the usage-forecast sensor."""

    forecast_start: str
    elapsed_hours: int
    forecast_avg: list[float]
    forecast_max: list[float]
    day_totals: dict[str, float]
    day_max: dict[str, float]


class WindowSpan(TypedDict):
    """A single charge window as {start, end} ISO timestamps."""

    start: str
    end: str


class WindowsAttributes(TypedDict, total=False):
    """Attributes published by the charge-windows sensor."""

    forecast_start: str | None
    windows: list[WindowSpan]
    next_window_start: str | None


class PlanWindow(TypedDict, total=False):
    """A charge window as reported in the plan sensor's attributes."""

    start: str
    end: str
    kwh: float
    test: bool


class PlanAttributes(TypedDict, total=False):
    """Attributes published by the charge-plan sensor."""

    forecast_start: str | None
    charge_plan: list[float]
    soc_projection: list[float]
    windows: list[PlanWindow]
    next_charge_start: str | None
    target_soc: float
    min_soc: float
    charger_power_kw: float
    planner: str
