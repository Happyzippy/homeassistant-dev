"""Pure forecast logic for EV Flow — no Home Assistant dependencies.

All functions here are pure: they take plain data structures and return
results without touching the state machine, the recorder, or entity
attributes. The sensor class in sensor.py is a thin adapter that calls
these functions from its event handlers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypedDict

from .const import (
    BATTERY_CAPACITY_KWH,
    FORECAST_HOURS,
    LAMBDA_PER_WEEK,
    MAX_HOURLY_KWH,
    MIN_HOURLY_KWH,
    MIN_SAMPLES,
)


class Bucket(TypedDict):
    """Running statistics for one (weekday, hour) bucket."""

    s: float  # weighted sum of samples
    w: float  # total weight
    M: float  # decayed max
    t: str  # ISO timestamp of last update


class DayTotal(TypedDict):
    """Running statistics for a weekday's daily total."""

    s: float
    w: float
    t: str


class DayMax(TypedDict):
    """Worst-case daily total for a weekday."""

    M: float
    t: str


def bucket_key(t: datetime) -> str:
    """Specific bucket for the hour containing t: '<weekday>-<hour>' in UTC."""
    if t.tzinfo is not None:
        t = t.astimezone(UTC)
    return f"{t.weekday()}-{t.hour}"


def daytype_key(t: datetime) -> str:
    """Day-type bucket for the hour containing t: 'w-<hour>' or 'e-<hour>'."""
    if t.tzinfo is not None:
        t = t.astimezone(UTC)
    return f"{'e' if t.weekday() >= 5 else 'w'}-{t.hour}"


def _decay(age_weeks: float) -> float:
    return LAMBDA_PER_WEEK**age_weeks


def _age_weeks(now: datetime, iso: str) -> float:
    return (now - datetime.fromisoformat(iso)).total_seconds() / (7 * 86400)


def record_sample(
    buckets: dict[str, Bucket], key: str, x: float, now: datetime
) -> None:
    """Update one bucket with a new sample, decaying old state by age."""
    x = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, x))
    b = buckets.get(key)
    if b is None:
        buckets[key] = {"s": x, "w": 1.0, "M": x, "t": now.isoformat()}
        return
    decay = _decay(_age_weeks(now, b["t"]))
    b["s"] = b["s"] * decay + x
    b["w"] = b["w"] * decay + 1.0
    b["M"] = max(b["M"] * decay, x)
    b["t"] = now.isoformat()


def record_day_total(
    day_totals: dict[int, DayTotal], wd: int, total_kwh: float, now: datetime
) -> None:
    """Update the weekday's daily-total average with 4-week decay."""
    x = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH * 24, total_kwh))
    b = day_totals.get(wd)
    if b is None:
        day_totals[wd] = {"s": x, "w": 1.0, "t": now.isoformat()}
        return
    decay = _decay(_age_weeks(now, b["t"]))
    b["s"] = b["s"] * decay + x
    b["w"] = b["w"] * decay + 1.0
    b["t"] = now.isoformat()


def record_day_max(
    day_max: dict[int, DayMax], wd: int, total_kwh: float, now: datetime
) -> None:
    """Update the weekday's worst-case daily total with 4-week decay."""
    x = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH * 24, total_kwh))
    b = day_max.get(wd)
    if b is None:
        day_max[wd] = {"M": x, "t": now.isoformat()}
        return
    decay = _decay(_age_weeks(now, b["t"]))
    b["M"] = max(b["M"] * decay, x)
    b["t"] = now.isoformat()


@dataclass
class ForecastResult:
    """Output of compute_forecast — everything the sensor publishes."""

    native_value: float
    forecast_start: str
    elapsed_hours: int
    forecast_avg: list[float]
    forecast_max: list[float]
    day_totals: dict[str, float]
    day_max: dict[str, float]


def compute_forecast(
    buckets: dict[str, Bucket],
    day_totals: dict[int, DayTotal],
    day_max: dict[int, DayMax],
    today_usage_hourly: dict[int, float],
    now: datetime,
) -> ForecastResult:
    """Compute the 168-hour forecast from current buckets and day stats.

    The horizon starts at today's UTC midnight: elapsed hours are filled
    with today's actual recorded usage, later hours use the buckets.
    """
    if now.tzinfo is not None:
        now = now.astimezone(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = now.hour
    avg: list[float] = []
    mx: list[float] = []
    for i in range(FORECAST_HOURS):
        if i < elapsed:
            v = round(today_usage_hourly.get(i, 0.0), 2)
            avg.append(v)
            mx.append(v)
            continue
        t = start + timedelta(hours=i)
        b = buckets.get(bucket_key(t))
        if b and b["w"] > 0:
            avg.append(round(b["s"] / b["w"], 2))
            mx.append(round(b["M"], 2))
        else:
            avg.append(0.0)
            mx.append(0.0)
    # Anchor each forecast day's total to the weekday's observed daily
    # average. Segments are aligned to UTC midnight.
    h0 = 24
    segments = [(0, min(h0, len(avg)))]
    for d in range(1, 8):
        a = h0 + (d - 1) * 24
        if a >= len(avg):
            break
        segments.append((a, min(a + 24, len(avg))))
    for a, b in segments:
        wd = (start + timedelta(hours=a)).weekday()
        dt = day_totals.get(wd)
        if not dt or dt["w"] <= 0:
            continue
        target = dt["s"] / dt["w"]
        done = sum(avg[i] for i in range(a, b) if i < elapsed)
        future = [i for i in range(a, b) if i >= elapsed]
        future_sum = sum(avg[i] for i in future)
        if future_sum > 0:
            scale = max(0.0, target - done) / future_sum
            for i in future:
                avg[i] = round(avg[i] * scale, 2)
    current = buckets.get(bucket_key(start))
    native_value = (
        round(current["s"] / current["w"], 2) if current and current["w"] > 0 else 0.0
    )
    return ForecastResult(
        native_value=native_value,
        forecast_start=start.isoformat(),
        elapsed_hours=elapsed,
        forecast_avg=avg,
        forecast_max=mx,
        day_totals={str(k): round(v["s"] / v["w"], 2) for k, v in day_totals.items()},
        day_max={str(k): round(v["M"], 2) for k, v in day_max.items()},
    )


@dataclass
class BackfillResult:
    """Output of backfill_from_states."""

    buckets: dict[str, Bucket]
    day_totals: dict[int, DayTotal]
    day_max: dict[int, DayMax]
    today_usage_hourly: dict[int, float]
    prev_soc: float | None


def backfill_from_states(
    states: list[tuple[datetime, float]],
    now: datetime,
    capacity_kwh: float = BATTERY_CAPACITY_KWH,
) -> BackfillResult:
    """Seed buckets and day stats from a sorted list of (timestamp, soc) pairs.

    Aggregates SOC deltas per hour, then builds specific (weekday, hour)
    buckets, day-type fallback buckets, and per-weekday day totals/max.
    """
    if now.tzinfo is not None:
        now = now.astimezone(UTC)
    today = now.date()
    # Aggregate SOC deltas per hour: one sample per hour.
    hourly: dict[datetime, float] = {}
    prev: float | None = None
    for t, soc in states:
        if prev is not None:
            hour = t.replace(minute=0, second=0, microsecond=0)
            kwh = (prev - soc) / 100 * capacity_kwh
            kwh = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, kwh))
            hourly[hour] = hourly.get(hour, 0.0) + kwh
        prev = soc

    today_usage_hourly: dict[int, float] = {}
    specific: dict[str, list[float]] = {}
    daytype: dict[str, list[float]] = {}
    latest: dict[str, datetime] = {}
    for t, kwh in hourly.items():
        if t.date() == today:
            today_usage_hourly[t.hour] = kwh
        specific.setdefault(bucket_key(t), []).append(kwh)
        daytype.setdefault(daytype_key(t), []).append(kwh)
        latest[bucket_key(t)] = t

    # Per-weekday daily totals.
    per_day: dict[tuple[int, int], float] = {}
    for t, kwh in hourly.items():
        per_day[(t.weekday(), t.date())] = (
            per_day.get((t.weekday(), t.date()), 0.0) + kwh
        )
    daily: dict[int, list[float]] = {}
    for (wd, _d), total in per_day.items():
        daily.setdefault(wd, []).append(total)
    day_totals: dict[int, DayTotal] = {}
    day_max: dict[int, DayMax] = {}
    for wd, totals in daily.items():
        if totals:
            avg = sum(totals) / len(totals)
            day_totals[wd] = {
                "s": avg * len(totals),
                "w": float(len(totals)),
                "t": now.isoformat(),
            }
            day_max[wd] = {"M": max(totals), "t": now.isoformat()}

    buckets: dict[str, Bucket] = {}
    # Specific weekday buckets keep their own avg/max once they have
    # enough samples; below MIN_SAMPLES the day-type profile fills in.
    for k1, vals in specific.items():
        if len(vals) < MIN_SAMPLES:
            continue
        avg = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, sum(vals) / len(vals)))
        m = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, max(vals)))
        buckets[k1] = {
            "s": avg * len(vals),
            "w": float(len(vals)),
            "M": m,
            "t": latest[k1].isoformat(),
        }
    for wd in range(7):
        for h in range(24):
            k1 = f"{wd}-{h}"
            if k1 in buckets:
                continue
            k2 = f"{'e' if wd >= 5 else 'w'}-{h}"
            dt_vals = daytype.get(k2, [])
            if not dt_vals:
                continue
            dt_avg = max(
                MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, sum(dt_vals) / len(dt_vals))
            )
            m = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, max(dt_vals)))
            buckets[k1] = {
                "s": dt_avg * 0.5,
                "w": 0.5,
                "M": m,
                "t": now.isoformat(),
            }
    prev_soc = states[-1][1] if states else None
    return BackfillResult(
        buckets=buckets,
        day_totals=day_totals,
        day_max=day_max,
        today_usage_hourly=today_usage_hourly,
        prev_soc=prev_soc,
    )
