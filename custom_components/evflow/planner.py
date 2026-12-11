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
    elapsed: int = 0,
) -> dict:
    """Plan charging over the forecast horizon.

    ``elapsed`` is the number of leading hours that are already past (the
    horizon starts at UTC midnight and elapsed hours carry actuals); they are
    never charge hours and never count as departures.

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
    windows: list[dict] = []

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

    # Charge windows: one per calendar day, anchored at its midnight (see
    # window_spans). A day with no departure merges with the next day's window.
    win_spans = window_spans(start, forecast_avg, elapsed)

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
            wd = t(w0).weekday()
            # Safety need: usage inside the window + the day's worst case
            # (day_max) + the min-SOC floor, minus what the sim already holds.
            sim_soc -= sum(usage[prev_end:w0])
            window_usage = sum(usage[w0 : min(w1, n)])
            needed = max(0.0, window_usage + day_max.get(wd, 0.0) + min_kwh - sim_soc)
            # Overcharge up to target SOC (full battery if the day's worst case
            # exceeds target) in hours at or below the window's average price.
            target_kwh = target_soc / 100 * capacity_kwh
            cap_kwh = capacity_kwh if day_max.get(wd, 0.0) > target_kwh else target_kwh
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
) -> dict:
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
    windows: list[dict] = []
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
    win_spans: list[tuple[int, int]] | None = None,
) -> dict:
    """LP planner: true cost minimum over the horizon via scipy.linprog.

    Variables: charge[i] (kWh in hour i) and soc[i] (percent at the start of
    hour i, i = 0..n). Minimizes sum(price[i] * charge[i]) minus a terminal
    credit that values the energy left in the battery at the given
    percentile of the horizon's effective prices (default 5th, matching the
    plot script). SOC must stay within [min_soc, cap] after the first hour,
    where cap is target_soc — except on days whose day_max (worst-case daily
    usage, UTC weekday key) exceeds target_soc% of capacity, where the cap
    is 100. Hours with any forecast usage are not chargeable. ``elapsed``
    leading hours are history already reflected in ``soc_now``: never
    chargeable and their usage is not subtracted again. When ``win_spans``
    is given (as from window_spans), charging is restricted to those hours.
    scipy is imported lazily so the deployed integration does not depend on
    it.

    Same output shape as plan_charge.
    """
    from scipy.optimize import linprog

    n = len(forecast_avg)
    # Elapsed hours are history already reflected in soc_now: never chargeable,
    # and their recorded usage is not subtracted again.
    usage = [0.0 if i < elapsed else v for i, v in enumerate(forecast_avg)]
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
        b_eq.append(-cap_pct * usage[i])

    target_kwh = target_soc / 100 * capacity_kwh
    # The min-SOC floor only binds once charging is possible; before the
    # first free hour the battery can be driven below it (nothing to do).
    first_free = next((i for i in range(n) if usage[i] <= 0 and i >= elapsed), n)

    def build_bounds(floor: float) -> list:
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
