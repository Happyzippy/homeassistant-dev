# EV Flow tracking math

How `sensor.usage_forecast` turns the car's SOC sensor into a 7-day hourly
usage forecast. All times are UTC; `weekday()` is Monday=0 … Sunday=6.

## 1. SOC → energy

Each change of the configured battery sensor yields:

```
kwh = (soc_prev − soc_now) / 100 × BATTERY_CAPACITY_KWH     # 77 kWh
```

Clamped to `[MIN_HOURLY_KWH, MAX_HOURLY_KWH]` = `[0, 60]` kWh per hour.
Charging (negative delta) clamps to 0 — charging is not usage.

## 2. Hourly aggregation

SOC deltas are accumulated into a pending value and finalized **once per
clock hour** (live: at each hour boundary; backfill: grouped by the hour of
each recorder state). One sample per hour, so avg/max reflect true hourly
usage, not individual SOC steps.

## 3. Buckets

Two bucket levels:

- **Specific:** `"<weekday>-<hour>"` — 168 buckets.
- **Day-type:** `"w-<hour>"` (Mon–Fri) or `"e-<hour>"` (Sat–Sun) — 48 buckets.

Each specific bucket stores `{"s", "w", "M", "t"}`:

- `s` — decayed sum of samples (kWh)
- `w` — decayed sample weight
- `M` — decayed maximum sample
- `t` — ISO timestamp of last update

### Forgetting factor (4-week half-life)

```
age_weeks = (now − t) / 7 days
decay     = λ ^ age_weeks,   λ = 0.5^(1/4) ≈ 0.841
```

On a new sample `x` in a bucket:

```
s = s·decay + x
w = w·decay + 1
M = max(M·decay, x)
t = now
```

So `s/w` is the decayed **average** kWh for that weekday-hour, `M` the
decayed **max**.

## 4. Backfill

On first run (or via the `evflow.backfill` service), up to 8 weeks
(`HISTORY_BACKFILL`) of SOC history is read via the recorder
(`state_changes_during_period`, in an executor job), converted as above,
aggregated per hour, then:

- Specific buckets with **≥ `MIN_SAMPLES` (3)** samples keep their own
  `avg = s/w` and `max` — daily totals match observed days.
- Buckets with fewer samples are filled from the **day-type hourly
  profile** with weight `w = 0.5` (lighter, so live data overrides quickly).
- Per-weekday **daily totals** are computed from per-day sums:
  - `day_totals[wd]` = running average (`s/w` form, same decay), exposed as
    the `day_totals` attribute.
  - `day_max[wd]` = decaying max (`M = max(M·decay, day_total)`), exposed as
    the `day_max` attribute — the worst-case track.

## 5. Live tracking

- Every SOC change accumulates into the pending hour.
- Every hour boundary: pending kWh → `_record` into the specific bucket.
- At each **midnight UTC**: the closed day's total kWh updates both
  `day_totals` (average) and `day_max` (decaying max) for that weekday.

## 6. Refresh (forecast output)

For the next `FORECAST_HOURS = 168` hours starting at the current hour:

```
forecast_avg[i] = s/w of bucket for that future (weekday, hour)   (0 if empty)
forecast_max[i] = M   of bucket for that future (weekday, hour)   (0 if empty)
```

Then each forecast **day** is anchored: its 24 `forecast_avg` values are
scaled by `day_totals[weekday] / day_sum`, so the day's total equals the
observed weekday average even if trips shift between hours.

## 7. State / attributes

- state: expected kWh for the **current** hour
- `forecast_start`: ISO time of hour 0
- `forecast_avg`, `forecast_max`: 168 hourly values
- `day_totals`, `day_max`: 7 per-weekday values (avg / worst case)
- raw `buckets` are persisted via `Store` (.storage/), not in entity attributes
