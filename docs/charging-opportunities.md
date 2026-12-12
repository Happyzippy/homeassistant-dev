# Charging opportunities (charge windows + charge plan)

The pipeline is three sensors, each derived from the previous one:

```
sensor.usage_forecast  →  sensor.charge_windows  →  sensor.charge_plan
 (learned statistics)     (window spans, OUTPUT)     (plan consumes windows as INPUT)
```

`sensor.charge_windows` is the only place window detection runs: it calls
`window_spans()` on forecast changes and exposes the spans as its `windows`
attribute (list of `{start, end}` ISO pairs; state is the next window's
start or `"none"`, also in `next_window_start`). `sensor.charge_plan` never
detects windows itself — it reads the `windows` attribute of
`sensor.charge_windows` and passes the spans into the planner as an explicit
parameter, then turns forecast + windows + prices into an advisory charge
schedule. `planner.py` stays pure Python and unit-tested without Home
Assistant.

## Inputs

- `forecast_avg` (168 hourly kWh) — detects trips (windows sensor input)
- `day_max` (per-weekday worst-case daily kWh) — sizes each charge
- hourly prices from the price sensor: `raw_today`/`raw_tomorrow` for
  actuals (tariff-inclusive), the `forecast` attribute (Carnot price
  forecast, spot-only) for the days beyond — with EDS's hourly
  `tariffs.tariffs` added on top — otherwise the current price held flat
- current SOC, and options: `target_soc` (default 80 %, the overcharge
  ceiling), `min_soc` (default 20 %, the safety floor),
  `charger_power_kw` (default 11 kW), `future_price_discount` (default 0 =
  off; additive DKK/kWh premium per day ahead, `price += premium × age in
  days` — future prices, especially low ones, are shifted UP with age
  because they are less trustworthy)

## Rule

Days are UTC **calendar days**, aligned to midnight (the first segment runs
from the current hour to the next midnight; later segments are full UTC
days).

- trip hours = hours with `forecast_avg[i] >= TRIP_THRESHOLD_KWH` (1 kWh)
- **deadline** of a day = its first trip hour − 30 min (`DEPARTURE_LEAD`),
  ignoring trips within the first `POST_MIDNIGHT_GRACE_HOURS` (3 h) after
  midnight — those are "driving home", not departures
- **window** = [arrival, deadline]: it opens at the latest trip before the
  deadline (the actual arrival home, even just after midnight) and closes at
  the deadline. If no trips are known before a deadline, the window opens at
  midnight — midnight is always assumed "home". The partial first segment
  never opens a window by itself.

Energy in a window has two tiers:

1. **Safety need** (always scheduled, cheapest hours first): `usage inside
   the window + day_max[wd of deadline day] + min_soc − running SOC`,
   clamped at 0 — the running SOC is simulated window by window, so each
   window accounts for charging and driving in all previous windows.
2. **Arbitrage overcharge** (only into hours priced below the window's
   average): the extra up to `target_soc`, so cheap hours fill the battery
   and expensive days stay at the safety minimum. Hours with any
forecast usage (`forecast_avg[i] > 0`) are never charge hours — the car is
driving then, even if the trip is too small to count as a deadline trip
(e.g. a lunch errand).

If no day in the horizon has any forecast trip, one opportunistic window
covers the whole horizon and tops up to `target_soc` in the cheapest hours.

If current SOC is below `min_soc`, the deficit is charged first, in the
cheapest hours from now on, regardless of windows (fail-safe).

## Output

`sensor.charge_windows`:

- state: ISO time of the next window's start, or `"none"`
- `windows`: list of `{start, end}` window spans (raw hour spans, UTC)
- `next_window_start`: ISO time of the next window's start, or null

`sensor.charge_plan`:

- state: ISO time of the next planned charge start, or `"none"`
- `charge_plan`: 168 values, kWh to charge in each hour (chartable)
- `soc_projection`: 168 values, projected SOC % at the start of each hour,
  following `charge_plan` minus `forecast_avg`
- `windows`: list of `{start, end, kwh}` charge windows

The plan is cheapest-hours-first within the safety need, so it is already the
lowest-cost feasible plan; `docs/live-plan.png` annotates the total cost.
- `next_charge_start`, plus the active `target_soc` / `min_soc` /
  `charger_power_kw`

## Notes / limitations (v1)

- Advisory only: nothing triggers the charger yet.
- Deadline detection uses `forecast_avg` (routine trips); energy sizing
  uses worst-case `day_max`/`forecast_max` — conservative on both sides.
- Prices beyond the raw series come from EDS's `forecast` attribute (Carnot);
  beyond that they are held flat at the current price. Negative prices are
  clamped at 0 (tariffs still apply, so effective cost is never negative).
  Surcharges already included in the price sensor's published values (EDS
  tariff config) are part of those values as-is.
- The plan is recomputed on every SOC/price change and hourly.
