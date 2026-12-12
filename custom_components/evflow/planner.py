"""Charging-opportunity planner for EV Flow.

Pure functions — no Home Assistant imports — so the planning logic is
unit-testable on its own. The charge-plan sensor feeds it the forecast
attributes, hourly prices, and current SOC; it returns how much to charge
in each of the next FORECAST_HOURS hours.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TypedDict
from zoneinfo import ZoneInfo

from .const import (
    DEPARTURE_LEAD,
    POST_MIDNIGHT_GRACE_HOURS,
    TRIP_THRESHOLD_KWH,
)
from .schemas import PlanWindow


class PlanResult(TypedDict):
    """Output of the planner functions — the charge plan plus window metadata."""

    charge_plan: list[float]
    windows: list[PlanWindow]
    next_charge_start: str | None
    soc_projection: list[float]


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


def _charge_blocks(start: datetime, charge: list[float]) -> list[PlanWindow]:
    """Contiguous charge_plan runs as {"start", "end", "kwh"} window dicts."""
    n = len(charge)
    blocks: list[PlanWindow] = []
    i = 0
    while i < n:
        if charge[i] > 1e-6:
            j = i
            while j < n and charge[j] > 1e-6:
                j += 1
            blocks.append(
                {
                    "start": (start + timedelta(hours=i)).isoformat(),
                    "end": (start + timedelta(hours=j - 1)).isoformat(),
                    "kwh": round(sum(charge[i:j]), 2),
                }
            )
            i = j
        else:
            i += 1
    return blocks


def window_spans(
    start: datetime, forecast_avg: list[float], elapsed: int = 0
) -> list[tuple[int, int]]:
    """Charge-window hour spans (w0, w1 exclusive) over the horizon.

    ``forecast_avg`` may include actuals in the leading ``elapsed`` hours;
    those are never trips/departures and never start a window. Every UTC
    calendar day gets a window, anchored at its midnight: it grows backwards to
    the last trip before that midnight (arrival home) and forwards to the
    day's first departure (trips within the post-midnight grace window count
    as arrivals). A day with no departure leaves the window open - it merges
    with the next day's window.
    """
    n = len(forecast_avg)
    usage = [0.0 if i < elapsed else v for i, v in enumerate(forecast_avg)]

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

    all_trips = trip_hours(usage)
    spans: list[tuple[int, int]] = []
    for a, b in segments:
        departures = [
            i
            for i in all_trips
            if a <= i < b and i - a >= POST_MIDNIGHT_GRACE_HOURS and i >= elapsed
        ]
        w1 = departures[0] if departures else b  # no departure -> whole day
        before = [i for i in all_trips if i < a]
        # never start a window in the elapsed past: hour 0 of the horizon is
        # today's midnight, so clamp the anchor to the first live hour
        w0 = max(max(before) if before else a, elapsed)
        if spans and w0 <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], w1))  # merge
        else:
            spans.append((w0, w1))
    return spans


def window_need(
    window_usage_kwh: float,
    day_requirement_kwh: float,
    min_kwh: float,
    sim_soc_kwh: float,
) -> float:
    """Safety energy a window must add: usage inside the window plus the
    served day's requirement (historical worst case or forecast sum) plus the
    min-SOC floor, minus what the sim already holds. Shared by all planners."""
    return max(0.0, window_usage_kwh + day_requirement_kwh + min_kwh - sim_soc_kwh)


def _day_requirement(
    start: datetime,
    usage: list[float],
    day_max: dict[int, float],
    i: int,
) -> float:
    """Energy the calendar day containing hour ``i`` may need: the larger of
    the weekday's historical worst case (day_max) and the forecast sum of
    that day — a planned trip in the forecast counts too, not just history."""
    n = len(usage)
    t = start + timedelta(hours=i)
    day0 = t.replace(hour=0, minute=0, second=0, microsecond=0)
    a = max(0, int((day0 - start).total_seconds() // 3600))
    b = min(n, a + 24)
    return max(day_max.get(t.weekday(), 0.0), sum(usage[a:b]))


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
    win_spans: list[tuple[int, int]],
    elapsed: int = 0,
) -> PlanResult:
    """Plan charging over the forecast horizon.

    ``win_spans`` are the charge-window hour spans (as from window_spans,
    computed by the charge-windows sensor): charging is planned inside them
    and they are reported back as the plan's ``windows``. ``elapsed`` is the
    number of leading hours that are already past (the horizon starts at UTC
    midnight and elapsed hours carry actuals); they are never charge hours
    and never count as departures.

    Days are UTC calendar days (midnight-aligned). Every calendar day gets
    a charge window, anchored at its midnight: it grows backwards to the last
    trip before that midnight (arrival home) and forwards to the day's first
    departure minus DEPARTURE_LEAD (trips within the post-midnight grace
    window count as arrivals, not departures). A day with no departure just
    extends the window, merging with the next day.

    Returns {"charge_plan", "windows", "next_charge_start", "soc_projection"}
    where charge_plan[i] is the kWh to charge in hour i of the horizon.
    """
    n = len(forecast_avg)

    def t(i: int) -> datetime:
        return start + timedelta(hours=i)

    # Elapsed hours are history already reflected in soc_now: their recorded
    # usage must not be subtracted again, only masked from charging/trips.
    usage = [0.0 if i < elapsed else v for i, v in enumerate(forecast_avg)]

    charge = [0.0] * n
    windows: list[PlanWindow] = []

    # Elapsed hours are history: never chargeable. Hours with forecast
    # usage are never charge hours either.
    free_hours = [i for i in range(n) if i >= elapsed and usage[i] <= 0]

    # Emergency floor: if we are below min SOC, charge that first in the
    # cheapest free hours from now on.
    soc_kwh = soc_now / 100 * capacity_kwh
    min_kwh = min_soc / 100 * capacity_kwh
    if soc_kwh < min_kwh:
        _fill_cheapest(charge, prices, free_hours, min_kwh - soc_kwh, charger_kw)
        soc_kwh = min_kwh

    # Charge windows come in as win_spans (computed by the charge-windows
    # sensor from the same forecast); a day with no departure merges with the
    # next day's window.

    # Running SOC estimate so each window accounts for charging and driving
    # in all previous windows, not just the starting SOC.
    if win_spans:
        sim_soc = soc_kwh
        prev_end = 0
        for w0, w1 in win_spans:
            hours = [
                i for i in range(w0, max(w0, w1)) if usage[i] <= 0 and i >= elapsed
            ]
            if not hours:
                continue
            # Safety need: usage inside the window + the requirement of the
            # day the window serves (the departure day it ends in, not the
            # anchor day it starts in) + the min-SOC floor, minus what the
            # sim already holds.
            sim_soc -= sum(usage[prev_end:w0])
            window_usage = sum(usage[w0 : min(w1, n)])
            req = _day_requirement(start, usage, day_max, min(w1, n) - 1)
            needed = window_need(window_usage, req, min_kwh, sim_soc)
            # Overcharge up to target SOC (full battery if the day's need
            # exceeds target).
            target_kwh = target_soc / 100 * capacity_kwh
            cap_kwh = capacity_kwh if req > target_kwh else target_kwh
            want = max(needed, cap_kwh - sim_soc)
            filled = _fill_cheapest(charge, prices, hours, needed, charger_kw)
            if want > needed:
                avg_price = sum(prices[i] for i in hours) / len(hours)
                cheap = [i for i in hours if prices[i] <= avg_price]
                filled += _fill_cheapest(
                    charge, prices, cheap, want - needed, charger_kw
                )
            sim_soc += filled - window_usage
            prev_end = w1
            windows.append(
                {
                    "start": t(w0).isoformat(),
                    "end": (t(w1) - DEPARTURE_LEAD).isoformat(),
                    "kwh": round(needed, 2),
                }
            )
    next_idx = next((i for i, c in enumerate(charge) if c > 0), None)
    # Projected SOC at the start of each hour, following the plan and the
    # forecast usage. Elapsed hours replay their actual usage, so the
    # projection starts at the implied SOC at the horizon start (midnight)
    # and declines to soc_now at the current hour.
    soc = max(
        0.0, min(100.0, soc_now + sum(forecast_avg[:elapsed]) / capacity_kwh * 100)
    )
    soc_projection: list[float] = []
    for i in range(n):
        soc_projection.append(round(soc, 1))
        u = forecast_avg[i] if i < elapsed else usage[i]
        soc = max(0.0, min(100.0, soc + (charge[i] - u) / capacity_kwh * 100))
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
    elapsed: int = 0,
) -> PlanResult:
    """Comparison planner: every night, charge in [window) until target SOC.

    Window hours are local hour-of-day in ``tz`` (default UTC). Charging stops
    at the target or when the window ends, whichever comes first. Elapsed
    hours are history already reflected in ``soc_now``: not chargeable and
    their usage is not subtracted again. Same output shape as plan_charge so
    the two plans can be compared directly.
    """
    n = len(forecast_avg)
    usage = [0.0 if i < elapsed else v for i, v in enumerate(forecast_avg)]
    charge = [0.0] * n
    sim_kwh = soc_now / 100 * capacity_kwh
    target_kwh = target_soc / 100 * capacity_kwh
    w0, w1 = window
    for i in range(n):
        tt = start + timedelta(hours=i)
        local_hour = tt.astimezone(tz).hour if tz else tt.hour
        if (
            i >= elapsed
            and w0 <= local_hour < w1
            and usage[i] <= 0
            and sim_kwh < target_kwh
        ):
            add = min(charger_kw, target_kwh - sim_kwh)
            charge[i] += add
            sim_kwh += add
        sim_kwh = max(0.0, min(capacity_kwh, sim_kwh - usage[i]))
    windows = _charge_blocks(start, charge)
    next_idx = next((i for i, c in enumerate(charge) if c > 0), None)
    # Elapsed hours replay their actual usage, so the projection starts at
    # the implied SOC at the horizon start and declines to soc_now now.
    soc = max(
        0.0, min(100.0, soc_now + sum(forecast_avg[:elapsed]) / capacity_kwh * 100)
    )
    soc_projection: list[float] = []
    for i in range(n):
        soc_projection.append(round(soc, 1))
        u = forecast_avg[i] if i < elapsed else usage[i]
        soc = max(0.0, min(100.0, soc + (charge[i] - u) / capacity_kwh * 100))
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
    elapsed: int = 0,
    *,
    win_spans: list[tuple[int, int]],
) -> PlanResult:
    """LP planner: true cost minimum over the horizon via scipy.linprog.

    Variables: charge[i] (kWh in hour i), soc[i] (percent at the start of
    hour i, i = 0..n), plus per-hour soft-bound slacks u[i] (floor) and c[i]
    (ceiling). Minimizes sum(price[i] * charge[i]) minus a terminal credit
    that values the energy left in the battery at the given percentile of the
    horizon's effective prices (default 5th, matching the plot script). SOC is
    hard-bounded to [0, 100] per hour (the min_soc floor binds from the first
    free hour, with a retry without it if infeasible), and BOTH ends are
    soft on every hour: soc above target_soc costs ``soft_ceil`` per point
    (above 100% only in windows serving a day whose requirement exceeds the
    target charge, so the LP fills to full before a long day), soc below 10%
    (or min_soc if lower) costs the dominant ``soft_floor`` — so the LP
    fills toward 100% before letting any hour dip below the floor, and only
    drifts past 80% when it pays. Hours with any forecast
    usage are not chargeable. ``elapsed`` leading hours are history already
    reflected in ``soc_now``: never chargeable and their usage is not
    subtracted again. ``win_spans`` (as from window_spans, computed by the
    charge-windows sensor) restricts charging to those hours. scipy is
    imported lazily so the deployed integration does not depend on it.

    Same output shape as plan_charge.
    """
    from scipy.optimize import linprog

    n = len(forecast_avg)
    # Elapsed hours are history already reflected in soc_now: never chargeable,
    # and their recorded usage is not subtracted again.
    usage = [0.0 if i < elapsed else v for i, v in enumerate(forecast_avg)]
    # charge[0..n-1], soc[n..2n], u[i] (per-hour soft floor slacks),
    # c[i] (per-hour soft ceiling slacks)
    nv = 4 * n + 1
    i_u, i_c = 2 * n + 1, 3 * n + 1
    cap_pct = 100.0 / capacity_kwh

    ordered = sorted(prices[:n])
    ref_price = ordered[min(n - 1, int(terminal_percentile * (n - 1)))]
    max_price = max(prices[:n]) if n else 0.0
    # per-hour soft bounds: soc above target costs soft_ceil per point, soc
    # below the floor level costs the dominant soft_floor — so the LP fills
    # toward 100% before letting any hour dip below the floor
    soft_ceil = 3.0 * (max_price + 1.0)
    soft_floor = 10.0 * (max_price + 1.0)

    c = [0.0] * nv
    for i in range(n):
        c[i] = prices[i]
    c[2 * n] = -ref_price * capacity_kwh / 100.0  # terminal SOC credit
    for i in range(n):
        c[i_u + i] = soft_floor * capacity_kwh / 100.0
        c[i_c + i] = soft_ceil * capacity_kwh / 100.0

    # soc[i+1] - soc[i] - cap_pct * charge[i] = -cap_pct * usage[i]
    a_eq: list[list[float]] = []
    b_eq: list[float] = []
    for i in range(n):
        row = [0.0] * nv
        row[i] = -cap_pct
        row[n + i] = -1.0
        row[n + i + 1] = 1.0
        a_eq.append(row)
        b_eq.append(-cap_pct * usage[i])

    # The min-SOC floor only binds once charging is possible; before the
    # first free hour the battery can be driven below it (nothing to do).
    first_free = next((i for i in range(n) if usage[i] <= 0 and i >= elapsed), n)

    # soft bounds on EVERY hour: ceiling soc[i] - c[i] <= ceil_level[i],
    # floor -soc[i] - u[i] <= -floor_level. The ceiling is target_soc
    # everywhere except in a window serving a high-requirement day (day
    # need above the target charge), which gets a 100% ceiling so the LP
    # fills to full before a long day instead of stopping at target.
    soft_floor_level = min(min_soc, 10.0)
    target_kwh = target_soc / 100.0 * capacity_kwh
    spans = win_spans
    ceil_level = [target_soc] * n
    for w0, w1 in spans:
        req = _day_requirement(start, usage, day_max or {}, min(w1, n) - 1)
        if req > target_kwh:
            for i in range(w0, min(w1, n)):
                ceil_level[i] = 100.0
    a_ub: list[list[float]] = []
    b_ub: list[float] = []
    for i in range(n):
        row = [0.0] * nv
        row[n + i] = 1.0
        row[i_c + i] = -1.0
        a_ub.append(row)
        b_ub.append(ceil_level[i])
    for i in range(n):
        row = [0.0] * nv
        row[n + i] = -1.0
        row[i_u + i] = -1.0
        a_ub.append(row)
        b_ub.append(-soft_floor_level)

    def build_bounds(floor: float) -> list[tuple[float, float]]:
        # elapsed hours are history: never chargeable; when win_spans is
        # given, charging is only allowed inside those windows
        in_window = [False] * n
        if win_spans:
            for w0, w1 in win_spans:
                for i in range(w0, min(w1, n)):
                    in_window[i] = True
        b = [
            (0.0, 0.0)
            if usage[i] > 0 or i < elapsed or (win_spans and not in_window[i])
            else (0.0, charger_kw)
            for i in range(n)
        ]
        b.append((soc_now, soc_now))  # pin soc[0] to the current SOC
        for i in range(n):
            b.append((floor if i >= first_free else 0.0, 100.0))
        for i in range(n):
            b.append((0.0, soft_floor_level))  # u[i]: per-hour floor slack
        for i in range(n):
            b.append((0.0, 100.0 - ceil_level[i]))  # c[i]: ceiling slack
        return b

    res = linprog(
        c,
        A_eq=a_eq,
        b_eq=b_eq,
        A_ub=a_ub,
        b_ub=b_ub,
        bounds=build_bounds(min_soc),
        method="highs",
    )
    if not res.success:
        # A big trip before the first chargeable hour can make the floor
        # unreachable; retry without it rather than failing.
        res = linprog(
            c,
            A_eq=a_eq,
            b_eq=b_eq,
            A_ub=a_ub,
            b_ub=b_ub,
            bounds=build_bounds(0.0),
            method="highs",
        )
    if not res.success:
        raise RuntimeError(f"LP infeasible: {res.message}")

    charge = [max(0.0, res.x[i]) for i in range(n)]
    soc = [float(res.x[n + i]) for i in range(n + 1)]

    windows = _charge_blocks(start, charge)
    next_idx = next((i for i, v in enumerate(charge) if v > 1e-6), None)
    # The LP holds SOC flat over elapsed hours (their usage is zeroed), so
    # back-compute the elapsed part of the projection from soc_now and the
    # actual recorded usage.
    projection = [round(s, 1) for s in soc[:n]]
    for i in range(min(elapsed, n)):
        back = sum(forecast_avg[i:elapsed]) / capacity_kwh * 100
        projection[i] = round(max(0.0, min(100.0, soc_now + back)), 1)
    return {
        "charge_plan": [round(v, 2) for v in charge],
        "windows": windows,
        "next_charge_start": (
            (start + timedelta(hours=next_idx)).isoformat()
            if next_idx is not None
            else None
        ),
        "soc_projection": projection,
    }
