"""Charging-opportunity planner for EV Flow.

Pure functions — no Home Assistant imports — so the planning logic is
unit-testable on its own. The charge-plan sensor feeds it the forecast
attributes, hourly prices, and current SOC; it returns how much to charge
in each of the next FORECAST_HOURS hours.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from .const import (
    DEPARTURE_LEAD,
    TRIP_THRESHOLD_KWH,
)


def trip_hours(forecast_avg: list[float]) -> list[int]:
    """Indices of forecast hours with at least TRIP_THRESHOLD_KWH usage."""
    return [i for i, v in enumerate(forecast_avg) if v >= TRIP_THRESHOLD_KWH]


def _fill_cheapest(
    charge: list[float],
    prices: list[float],
    hour_indices: list[int],
    energy_kwh: float,
    charger_kw: float,
) -> float:
    """Spread energy_kwh over the given hours, cheapest price first.

    Respects the per-hour charger cap (charger_kw * 1h) minus whatever is
    already planned in that hour. Returns the energy actually scheduled.
    """
    remaining = energy_kwh
    ordered = sorted(
        hour_indices,
        key=lambda i: prices[i] if i < len(prices) else float("inf"),
    )
    for i in ordered:
        if remaining <= 0:
            break
        add = min(charger_kw - charge[i], remaining)
        if add > 0:
            charge[i] += add
            remaining -= add
    return energy_kwh - remaining


def plan_charge(
    start: datetime,
    forecast_avg: list[float],
    day_max: dict[int, float],
    prices: list[float],
    soc_now: float,
    target_soc: float,
    min_soc: float,
    charger_kw: float,
    capacity_kwh: float,
) -> dict:
    """Plan charging over the forecast horizon.

    For each forecast day with trips, the readiness deadline is the first
    trip hour minus DEPARTURE_LEAD; the charge window runs from the
    previous day's arrival (last trip hour plus ARRIVAL_LAG) to that
    deadline. Energy (the deadline day's worst-case total) is scheduled in
    the cheapest hours of the window. Days without trips get one
    opportunistic top-up window to target SOC.

    Returns {"charge_plan", "windows", "next_charge_start"} where
    charge_plan[i] is the kWh to charge in hour i of the horizon.
    """
    n = len(forecast_avg)

    def t(i: int) -> datetime:
        return start + timedelta(hours=i)

    charge = [0.0] * n
    windows: list[dict] = []

    # Hours in which the car is forecast to drive are never charge hours.
    free_hours = [i for i in range(n) if forecast_avg[i] <= 0]

    # Emergency floor: if we are below min SOC, charge that first in the
    # cheapest free hours from now on.
    soc_kwh = soc_now / 100 * capacity_kwh
    min_kwh = min_soc / 100 * capacity_kwh
    if soc_kwh < min_kwh:
        _fill_cheapest(charge, prices, free_hours, min_kwh - soc_kwh, charger_kw)

    # Calendar-day segments aligned to UTC midnight, not to the current hour:
    # segment 0 is [start, next midnight), later segments are full UTC days.
    midnight = (start + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    h0 = max(1, int((midnight - start).total_seconds() // 3600))
    segments: list[tuple[int, int]] = [(0, min(h0, n))]
    for d in range(1, 8):
        a = h0 + (d - 1) * 24
        if a >= n:
            break
        segments.append((a, min(a + 24, n)))

    # Per-calendar-day trip hours, deadlines, arrivals.
    first_trip: dict[int, int] = {}
    last_trip: dict[int, int] = {}
    for d, (a, b) in enumerate(segments):
        trips = [i for i in range(a, b) if forecast_avg[i] >= TRIP_THRESHOLD_KWH]
        if trips:
            first_trip[d] = trips[0]
            last_trip[d] = trips[-1]

    # A window opens at an arrival (the last trip of a calendar day) and
    # closes at the next calendar day's deadline (its first trip minus
    # DEPARTURE_LEAD). The partial first segment never opens a window by
    # itself — if the car is out midday, its trips are only "arrival home".
    deadline_days = [d for d in sorted(first_trip) if d > 0]
    if deadline_days:
        for d in deadline_days:
            if d - 1 in last_trip:
                w0 = last_trip[d - 1]  # arrived home after the previous day's last trip
            elif d - 1 == 0:
                w0 = segments[0][1]  # no trips today: car presumed away until midnight
            else:
                w0 = segments[d - 1][0]  # full day without trips: home all day
            w1 = first_trip[d]  # charge up to (not including) the trip hour
            hours = [i for i in range(w0, max(w0, w1)) if forecast_avg[i] <= 0]
            if not hours:
                continue
            wd = t(h0 + (d - 1) * 24).weekday()
            energy = day_max.get(wd, 0.0)
            _fill_cheapest(charge, prices, hours, energy, charger_kw)
            windows.append(
                {
                    "start": t(w0).isoformat(),
                    "end": (t(first_trip[d]) - DEPARTURE_LEAD).isoformat(),
                    "kwh": round(energy, 2),
                }
            )
    else:
        # No forecast trips at all: opportunistic top-up to target SOC.
        target_kwh = target_soc / 100 * capacity_kwh
        _fill_cheapest(
            charge, prices, free_hours, max(0.0, target_kwh - soc_kwh), charger_kw
        )
        if target_kwh > soc_kwh:
            windows.append(
                {
                    "start": t(0).isoformat(),
                    "end": t(n - 1).isoformat(),
                    "kwh": round(target_kwh - soc_kwh, 2),
                }
            )

    next_idx = next((i for i, c in enumerate(charge) if c > 0), None)
    return {
        "charge_plan": [round(c, 2) for c in charge],
        "windows": windows,
        "next_charge_start": t(next_idx).isoformat() if next_idx is not None else None,
    }
