# Charging opportunities (charge plan)

`sensor.charge_plan` turns the usage forecast (`sensor.usage_forecast`)
plus the electricity price sensor into an advisory charge schedule.
It is a separate entity from the forecast sensor on purpose: the forecast
owns learned statistics, the plan is a derived decision with different
inputs and triggers. Both share `planner.py`, which is pure Python and
unit-tested without Home Assistant.

## Inputs

- `forecast_avg` (168 hourly kWh) — detects trips
- `day_max` (per-weekday worst-case daily kWh) — sizes each charge
- hourly prices from the price sensor (raw series attribute if present,
  otherwise the current price held flat)
- current SOC, and options: `target_soc` (default 80 %), `min_soc`
  (default 20 %), `charger_power_kw` (default 11 kW)

## Rule

For each forecast **calendar day** `d` (UTC days, aligned to midnight — the
first segment runs from the current hour to the next midnight, later segments
are full UTC days):

- trip hours = hours with `forecast_avg[i] >= TRIP_THRESHOLD_KWH` (1 kWh)
- **deadline** of day `d` = first trip hour of `d` − 30 min
  (`DEPARTURE_LEAD`) — be at target SOC by then
- **arrival** after day `d` = last trip hour of `d` + 30 min
  (`ARRIVAL_LAG`) — the window opens here

A charge window runs from an arrival to the next day's deadline. The partial
first segment (now → midnight) never opens a window by itself: if the car is
out midday, its trips only count as "arrival home tonight", and the first
window opens at that arrival and closes at tomorrow's first trip. If the
first segment has no trips, the car is presumed away until midnight.

The energy scheduled in a window is `day_max[weekday of the deadline day]` —
the worst-case daily total — placed in the **cheapest hours of the
window**, each hour capped at `charger_power_kw` kWh. Hours with any
forecast usage (`forecast_avg[i] > 0`) are never charge hours — the car is
driving then, even if the trip is too small to count as a deadline trip
(e.g. a lunch errand).

If no day in the horizon has any forecast trip, one opportunistic window
covers the whole horizon and tops up to `target_soc` in the cheapest hours.

If current SOC is below `min_soc`, the deficit is charged first, in the
cheapest hours from now on, regardless of windows (fail-safe).

## Output

- state: ISO time of the next planned charge start, or `"none"`
- `charge_plan`: 168 values, kWh to charge in each hour (chartable)
- `windows`: list of `{start, end, kwh}` charge windows
- `next_charge_start`, plus the active `target_soc` / `min_soc` /
  `charger_power_kw`

## Notes / limitations (v1)

- Advisory only: nothing triggers the charger yet.
- Deadline detection uses `forecast_avg` (routine trips); energy sizing
  uses worst-case `day_max`/`forecast_max` — conservative on both sides.
- Prices beyond the available raw series are held flat at the current price.
- The plan is recomputed on every SOC/price change and hourly.
