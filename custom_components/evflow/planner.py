"""Charging-opportunity planner for EV Flow.

Pure functions — no Home Assistant imports — so the planning logic is
unit-testable on its own. The charge-plan sensor feeds it the forecast
attributes, hourly prices, and current SOC; it returns how much to charge
in each of the next FORECAST_HOURS hours.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .const import (
    DEPARTURE_LEAD,
    POST_MIDNIGHT_GRACE_HOURS,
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

    Days are UTC calendar days (midnight-aligned). A calendar day's
    deadline is its first trip hour outside the post-midnight grace window,
    minus DEPARTURE_LEAD. A charge window opens at the latest trip before
    that deadline (the arrival home; midnight if no trips are known) and
    closes at the deadline. Energy (the deadline day's worst-case total,
    day_max) is scheduled in the cheapest free hours of the window. With no
    trips at all, one opportunistic window tops up to target SOC.

    Returns {"charge_plan", "windows", "next_charge_start"} where
    charge_plan[i] is the kWh to charge in hour i of the horizon.
    """
    n = len(forecast_avg)

    def t(i: int) -> datetime:
        return start + timedelta(hours=i)

    charge = [0.0] * n
    windows: list[dict] = []

    # Hours in which the car is forecast to drive are never charge hours.
    # Hour 0 is the current, partly elapsed hour: its bucket is a weekday
    # average, so a trip already driven today must not block charging now
    # or create a deadline. Treat only hours > 0 as trips.
    free_hours = [i for i in range(n) if forecast_avg[i] <= 0 or i == 0]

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

    # Per-calendar-day deadlines. Trips within the grace window after
    # midnight count as arrivals (driving home), not as departure deadlines.
    all_trips = [i for i in trip_hours(forecast_avg) if i > 0]
    first_trip: dict[int, int] = {}
    for d, (a, b) in enumerate(segments):
        departures = [
            i for i in all_trips if a <= i < b and i - a >= POST_MIDNIGHT_GRACE_HOURS
        ]
        if departures:
            first_trip[d] = departures[0]

    # A window opens at an arrival (the last trip of a calendar day) and
    # closes at the next calendar day's deadline (its first trip minus
    # DEPARTURE_LEAD). The partial first segment never opens a window by
    # itself — if the car is out midday, its trips are only "arrival home".
    deadline_days = [d for d in sorted(first_trip) if d > 0]
    if deadline_days:
        # Running SOC estimate so each window accounts for charging and
        # driving in all previous windows, not just the starting SOC.
        sim_soc = soc_kwh
        prev_end = 0
        for d in deadline_days:
            # The window opens at the latest trip before the deadline — the
            # actual arrival home, even if that was just after midnight.
            prior = [i for i in all_trips if i < first_trip[d]]
            if prior:
                w0 = max(prior)  # actual arrival: latest trip before the deadline
            else:
                # No known trips before the deadline: midnight is always
                # assumed "home", so the window opens at the midnight that
                # starts the deadline day.
                w0 = segments[d][0]
            w1 = first_trip[d]  # charge up to (not including) the trip hour
            hours = [i for i in range(w0, max(w0, w1)) if forecast_avg[i] <= 0]
            if not hours:
                continue
            wd = t(segments[d][0]).weekday()
            # Safety requirement: cover the usage inside the window itself,
            # the worst-case day after the deadline, and still end >= min SOC.
            sim_soc -= sum(forecast_avg[prev_end:w0])
            window_usage = sum(forecast_avg[w0 : min(w1, n)])
            needed = max(0.0, window_usage + day_max.get(wd, 0.0) + min_kwh - sim_soc)
            # Overcharge as much as possible, but only up to target SOC —
            # unless the deadline day's worst-case usage exceeds what target
            # SOC holds, in which case the full battery is allowed. Charging
            # happens only in hours cheaper than the window's average price
            # (arbitrage) — the first, most certain night fills first.
            target_kwh = target_soc / 100 * capacity_kwh
            cap_kwh = capacity_kwh if day_max.get(wd, 0.0) > target_kwh else target_kwh
            want = max(needed, cap_kwh - sim_soc)
            filled = _fill_cheapest(charge, prices, hours, needed, charger_kw)
            if want > needed:
                avg_price = sum(prices[i] for i in hours) / len(hours)
                cheap = [i for i in hours if prices[i] < avg_price]
                filled += _fill_cheapest(
                    charge, prices, cheap, want - needed, charger_kw
                )
            sim_soc += filled - window_usage
            prev_end = w1
            windows.append(
                {
                    "start": t(w0).isoformat(),
                    "end": (t(first_trip[d]) - DEPARTURE_LEAD).isoformat(),
                    "kwh": round(needed, 2),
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
    # Projected SOC at the start of each hour, following the plan and the
    # forecast usage.
    soc = soc_now
    soc_projection: list[float] = []
    for i in range(n):
        soc_projection.append(round(soc, 1))
        soc = max(
            0.0, min(100.0, soc + (charge[i] - forecast_avg[i]) / capacity_kwh * 100)
        )
    return {
        "charge_plan": [round(c, 2) for c in charge],
        "windows": windows,
        "next_charge_start": t(next_idx).isoformat() if next_idx is not None else None,
        "soc_projection": soc_projection,
    }


def plan_charge_nightly(
    start: datetime,
    forecast_avg: list[float],
    prices: list[float],
    soc_now: float,
    target_soc: float = 80.0,
    charger_kw: float = 11.0,
    capacity_kwh: float = 77.0,
    window: tuple[int, int] = (0, 5),
    tz: ZoneInfo | None = None,
) -> dict:
    """Comparison planner: every night, charge in [window) until target SOC.

    Window hours are local hour-of-day in ``tz`` (default UTC). Charging stops
    at the target or when the window ends, whichever comes first. Same output
    shape as plan_charge so the two plans can be compared directly.
    """
    n = len(forecast_avg)
    charge = [0.0] * n
    windows: list[dict] = []
    sim_kwh = soc_now / 100 * capacity_kwh
    target_kwh = target_soc / 100 * capacity_kwh
    w0, w1 = window
    for i in range(n):
        tt = start + timedelta(hours=i)
        local_hour = tt.astimezone(tz).hour if tz else tt.hour
        if w0 <= local_hour < w1 and forecast_avg[i] <= 0 and sim_kwh < target_kwh:
            add = min(charger_kw, target_kwh - sim_kwh)
            charge[i] += add
            sim_kwh += add
        sim_kwh = max(0.0, min(capacity_kwh, sim_kwh - forecast_avg[i]))
    i = 0
    while i < n:
        if charge[i] > 0:
            j = i
            while j < n and charge[j] > 0:
                j += 1
            windows.append(
                {
                    "start": (start + timedelta(hours=i)).isoformat(),
                    "end": (start + timedelta(hours=j - 1)).isoformat(),
                    "kwh": round(sum(charge[i:j]), 2),
                }
            )
            i = j
        else:
            i += 1
    next_idx = next((i for i, c in enumerate(charge) if c > 0), None)
    soc = soc_now
    soc_projection: list[float] = []
    for i in range(n):
        soc_projection.append(round(soc, 1))
        soc = max(
            0.0, min(100.0, soc + (charge[i] - forecast_avg[i]) / capacity_kwh * 100)
        )
    return {
        "charge_plan": [round(c, 2) for c in charge],
        "windows": windows,
        "next_charge_start": (
            (start + timedelta(hours=next_idx)).isoformat()
            if next_idx is not None
            else None
        ),
        "soc_projection": soc_projection,
    }


def plan_charge_lp(
    start: datetime,
    forecast_avg: list[float],
    prices: list[float],
    soc_now: float,
    min_soc: float = 20.0,
    charger_kw: float = 11.0,
    capacity_kwh: float = 77.0,
    terminal_percentile: float = 0.05,
    target_soc: float = 80.0,
    day_max: dict[int, float] | None = None,
) -> dict:
    """LP planner: true cost minimum over the horizon via scipy.linprog.

    Variables: charge[i] (kWh in hour i) and soc[i] (percent at the start of
    hour i, i = 0..n). Minimizes sum(price[i] * charge[i]) minus a terminal
    credit that values the energy left in the battery at the given
    percentile of the horizon's effective prices (default 5th, matching the
    plot script). SOC must stay within [min_soc, cap] after the first hour,
    where cap is target_soc — except on days whose day_max (worst-case daily
    usage, UTC weekday key) exceeds target_soc% of capacity, where the cap
    is 100. Hours with any forecast usage are not chargeable. scipy is
    imported lazily so the deployed integration does not depend on it.

    Same output shape as plan_charge.
    """
    from scipy.optimize import linprog

    n = len(forecast_avg)
    nv = 2 * n + 1  # charge[0..n-1], soc[0..n]
    cap_pct = 100.0 / capacity_kwh

    ordered = sorted(prices[:n])
    ref_price = ordered[min(n - 1, int(terminal_percentile * (n - 1)))]

    c = [0.0] * nv
    for i in range(n):
        c[i] = prices[i]
    c[-1] = -ref_price * capacity_kwh / 100.0  # terminal SOC credit

    # soc[i+1] - soc[i] - cap_pct * charge[i] = -cap_pct * usage[i]
    a_eq = []
    b_eq = []
    for i in range(n):
        row = [0.0] * nv
        row[i] = -cap_pct
        row[n + i] = -1.0
        row[n + i + 1] = 1.0
        a_eq.append(row)
        b_eq.append(-cap_pct * forecast_avg[i])

    target_kwh = target_soc / 100 * capacity_kwh
    # The min-SOC floor only binds once charging is possible; before the
    # first free hour the battery can be driven below it (nothing to do).
    first_free = next((i for i in range(n) if forecast_avg[i] <= 0), n)

    def build_bounds(floor: float) -> list:
        # hour 0 is the current hour: a trip already driven today (bucket
        # average) must not block charging now
        b = [
            (0.0, 0.0) if forecast_avg[i] > 0 and i > 0 else (0.0, charger_kw)
            for i in range(n)
        ]
        b.append((soc_now, soc_now))
        for i in range(n):
            wd = (start + timedelta(hours=i)).weekday()
            cap = 100.0 if day_max and day_max.get(wd, 0.0) > target_kwh else target_soc
            b.append((floor if i >= first_free else 0.0, cap))
        return b

    res = linprog(c, A_eq=a_eq, b_eq=b_eq, bounds=build_bounds(min_soc), method="highs")
    if not res.success:
        # A big trip before the first chargeable hour can make the floor
        # unreachable; retry without it rather than failing.
        res = linprog(c, A_eq=a_eq, b_eq=b_eq, bounds=build_bounds(0.0), method="highs")
    if not res.success:
        raise RuntimeError(f"LP infeasible: {res.message}")

    charge = [max(0.0, res.x[i]) for i in range(n)]
    soc = [float(res.x[n + i]) for i in range(n + 1)]

    windows: list[dict] = []
    i = 0
    while i < n:
        if charge[i] > 1e-6:
            j = i
            while j < n and charge[j] > 1e-6:
                j += 1
            windows.append(
                {
                    "start": (start + timedelta(hours=i)).isoformat(),
                    "end": (start + timedelta(hours=j - 1)).isoformat(),
                    "kwh": round(sum(charge[i:j]), 2),
                }
            )
            i = j
        else:
            i += 1
    next_idx = next((i for i, v in enumerate(charge) if v > 1e-6), None)
    return {
        "charge_plan": [round(v, 2) for v in charge],
        "windows": windows,
        "next_charge_start": (
            (start + timedelta(hours=next_idx)).isoformat()
            if next_idx is not None
            else None
        ),
        "soc_projection": [round(s, 1) for s in soc[:n]],
    }
