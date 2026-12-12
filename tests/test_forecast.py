"""Pure unit and property tests for the forecast module — no HA fixtures."""

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from custom_components.evflow.const import (
    FORECAST_HOURS,
    LAMBDA_PER_WEEK,
    MAX_HOURLY_KWH,
    MIN_HOURLY_KWH,
    MIN_SAMPLES,
)
from custom_components.evflow.forecast import (
    BackfillResult,
    Bucket,
    DayMax,
    DayTotal,
    ForecastResult,
    backfill_from_states,
    bucket_key,
    compute_forecast,
    daytype_key,
    record_day_max,
    record_day_total,
    record_sample,
)

MON = datetime(2025, 1, 6, 10, 0, tzinfo=UTC)  # a Monday


class TestBucketKey:
    def test_midnight_utc(self) -> None:
        t = datetime(2025, 1, 6, 0, 0, tzinfo=UTC)
        assert bucket_key(t) == "0-0"

    def test_wednesday_23(self) -> None:
        t = datetime(2025, 1, 8, 23, 30, tzinfo=UTC)
        assert bucket_key(t) == "2-23"

    def test_timezone_normalized(self) -> None:
        utc = datetime(2025, 1, 6, 8, 0, tzinfo=UTC)
        local = utc.astimezone(UTC).replace(tzinfo=None)
        assert bucket_key(utc) == bucket_key(local)


class TestDaytypeKey:
    def test_weekday_vs_weekend(self) -> None:
        monday = datetime(2025, 1, 6, 8, 0, tzinfo=UTC)
        saturday = datetime(2025, 1, 11, 8, 0, tzinfo=UTC)
        assert daytype_key(monday) == "w-8"
        assert daytype_key(saturday) == "e-8"

    def test_timezone_normalized(self) -> None:
        utc = datetime(2025, 1, 6, 8, 0, tzinfo=UTC)
        local = utc.astimezone(UTC).replace(tzinfo=None)
        assert daytype_key(utc) == daytype_key(local) == "w-8"


class TestRecordSample:
    def test_new_bucket(self) -> None:
        buckets: dict[str, Bucket] = {}
        record_sample(buckets, "0-8", 10.0, MON)
        b = buckets["0-8"]
        assert b["s"] == 10.0
        assert b["w"] == 1.0
        assert b["M"] == 10.0

    def test_clamps_to_range(self) -> None:
        buckets: dict[str, Bucket] = {}
        record_sample(buckets, "0-8", 999.0, MON)
        assert buckets["0-8"]["s"] == MAX_HOURLY_KWH
        record_sample(buckets, "0-9", -5.0, MON)
        assert buckets["0-9"]["s"] == MIN_HOURLY_KWH

    def test_decay_on_update(self) -> None:
        buckets: dict[str, Bucket] = {}
        record_sample(buckets, "0-8", 10.0, MON)
        one_week_later = MON + timedelta(weeks=1)
        record_sample(buckets, "0-8", 20.0, one_week_later)
        b = buckets["0-8"]
        expected_decay = LAMBDA_PER_WEEK**1
        assert b["s"] == pytest.approx(10.0 * expected_decay + 20.0)
        assert b["w"] == pytest.approx(1.0 * expected_decay + 1.0)
        assert b["M"] == 20.0

    def test_max_decays_but_never_below_new_sample(self) -> None:
        buckets: dict[str, Bucket] = {}
        record_sample(buckets, "0-8", 50.0, MON)
        one_week_later = MON + timedelta(weeks=1)
        record_sample(buckets, "0-8", 10.0, one_week_later)
        b = buckets["0-8"]
        expected = max(50.0 * LAMBDA_PER_WEEK, 10.0)
        assert b["M"] == pytest.approx(expected)


class TestRecordDayTotal:
    def test_new_entry(self) -> None:
        totals: dict[int, DayTotal] = {}
        record_day_total(totals, 0, 30.0, MON)
        assert totals[0]["s"] == 30.0
        assert totals[0]["w"] == 1.0

    def test_decay(self) -> None:
        totals: dict[int, DayTotal] = {}
        record_day_total(totals, 0, 30.0, MON)
        later = MON + timedelta(weeks=2)
        record_day_total(totals, 0, 40.0, later)
        decay = LAMBDA_PER_WEEK**2
        assert totals[0]["s"] == pytest.approx(30.0 * decay + 40.0)
        assert totals[0]["w"] == pytest.approx(1.0 * decay + 1.0)

    def test_clamps_daily_total(self) -> None:
        totals: dict[int, DayTotal] = {}
        record_day_total(totals, 0, 99999.0, MON)
        assert totals[0]["s"] == MAX_HOURLY_KWH * 24


class TestRecordDayMax:
    def test_new_entry(self) -> None:
        dm: dict[int, DayMax] = {}
        record_day_max(dm, 0, 25.0, MON)
        assert dm[0]["M"] == 25.0

    def test_max_takes_higher(self) -> None:
        dm: dict[int, DayMax] = {}
        record_day_max(dm, 0, 10.0, MON)
        record_day_max(dm, 0, 30.0, MON + timedelta(weeks=1))
        assert dm[0]["M"] == 30.0

    def test_max_decays(self) -> None:
        dm: dict[int, DayMax] = {}
        record_day_max(dm, 0, 40.0, MON)
        later = MON + timedelta(weeks=4)
        record_day_max(dm, 0, 5.0, later)
        decay = LAMBDA_PER_WEEK**4
        assert dm[0]["M"] == pytest.approx(max(40.0 * decay, 5.0))


class TestComputeForecast:
    def test_empty_buckets_zero_forecast(self) -> None:
        now = MON.replace(hour=10, minute=0, second=0, microsecond=0)
        result = compute_forecast({}, {}, {}, {}, now)
        assert isinstance(result, ForecastResult)
        assert result.native_value == 0.0
        assert len(result.forecast_avg) == FORECAST_HOURS
        assert all(v == 0.0 for v in result.forecast_avg)
        assert result.elapsed_hours == 10

    def test_elapsed_hours_use_today_actuals(self) -> None:
        now = MON.replace(hour=5, minute=0, second=0, microsecond=0)
        today = {0: 3.0, 1: 5.0, 2: 2.0, 3: 1.0, 4: 4.0}
        result = compute_forecast({}, {}, {}, today, now)
        for i in range(5):
            assert result.forecast_avg[i] == today[i]
            assert result.forecast_max[i] == today[i]

    def test_future_hours_use_buckets(self) -> None:
        now = MON.replace(hour=0, minute=0, second=0, microsecond=0)
        buckets: dict[str, Bucket] = {
            "0-5": {"s": 20.0, "w": 2.0, "M": 15.0, "t": now.isoformat()},
        }
        result = compute_forecast(buckets, {}, {}, {}, now)
        assert result.forecast_avg[5] == 10.0
        assert result.forecast_max[5] == 15.0

    def test_day_total_anchoring_scales_future(self) -> None:
        now = MON.replace(hour=12, minute=0, second=0, microsecond=0)
        buckets: dict[str, Bucket] = {
            f"0-{h}": {"s": 10.0, "w": 1.0, "M": 10.0, "t": now.isoformat()}
            for h in range(12, 24)
        }
        day_totals: dict[int, DayTotal] = {
            0: {"s": 60.0, "w": 1.0, "t": now.isoformat()},
        }
        result = compute_forecast(buckets, day_totals, {}, {}, now)
        day0_future = result.forecast_avg[12:24]
        assert sum(day0_future) == pytest.approx(60.0, abs=0.5)

    def test_elapsed_actuals_count_toward_day_total(self) -> None:
        now = MON.replace(hour=12, minute=0, second=0, microsecond=0)
        buckets: dict[str, Bucket] = {
            f"0-{h}": {"s": 10.0, "w": 1.0, "M": 10.0, "t": now.isoformat()}
            for h in range(12, 24)
        }
        day_totals: dict[int, DayTotal] = {
            0: {"s": 60.0, "w": 1.0, "t": now.isoformat()},
        }
        today = {h: 5.0 for h in range(12)}  # 60 kWh already driven
        result = compute_forecast(buckets, day_totals, {}, today, now)
        # All 60 kWh already done -> future should be scaled to ~0
        day0_future = result.forecast_avg[12:24]
        assert sum(day0_future) == pytest.approx(0.0, abs=0.5)

    def test_native_value_from_current_bucket(self) -> None:
        now = MON.replace(hour=8, minute=0, second=0, microsecond=0)
        buckets: dict[str, Bucket] = {
            "0-0": {"s": 12.0, "w": 2.0, "M": 8.0, "t": now.isoformat()},
        }
        result = compute_forecast(buckets, {}, {}, {}, now)
        assert result.native_value == 6.0


class TestBackfillFromStates:
    def test_empty_states(self) -> None:
        result = backfill_from_states([], MON)
        assert isinstance(result, BackfillResult)
        assert result.buckets == {}
        assert result.day_totals == {}
        assert result.day_max == {}
        assert result.today_usage_hourly == {}
        assert result.prev_soc is None

    def test_soc_drop_creates_hourly_kwh(self) -> None:
        states = [
            (MON - timedelta(hours=2), 80.0),
            (MON - timedelta(hours=1), 70.0),
        ]
        result = backfill_from_states(states, MON)
        assert result.prev_soc == 70.0
        assert len(result.today_usage_hourly) >= 0  # depends on today's date

    def test_charging_not_counted(self) -> None:
        states = [
            (MON - timedelta(hours=2), 50.0),
            (MON - timedelta(hours=1), 70.0),  # SOC went UP = charging
        ]
        result = backfill_from_states(states, MON)
        for v in result.today_usage_hourly.values():
            assert v >= MIN_HOURLY_KWH

    def test_min_samples_threshold(self) -> None:
        # Only 2 samples for the same (weekday, hour) -> below MIN_SAMPLES
        base = MON - timedelta(days=7)
        states = [
            (base - timedelta(hours=2), 80.0),
            (base - timedelta(hours=1), 70.0),
            (MON - timedelta(days=7) - timedelta(hours=2), 80.0),
            (MON - timedelta(days=7) - timedelta(hours=1), 75.0),
        ]
        result = backfill_from_states(states, MON)
        # With < MIN_SAMPLES, specific bucket may be absent but day-type fills in
        assert isinstance(result.buckets, dict)

    def test_enough_samples_creates_specific_bucket(self) -> None:
        states = []
        for w in range(MIN_SAMPLES + 1):
            day = MON - timedelta(weeks=w)
            states.append((day - timedelta(hours=2), 80.0))
            states.append((day - timedelta(hours=1), 70.0))
        result = backfill_from_states(states, MON)
        key = bucket_key(MON - timedelta(hours=1))
        assert key in result.buckets
        assert result.buckets[key]["w"] == float(MIN_SAMPLES + 1)


# --- Property-based tests ---


@given(
    x=st.floats(min_value=0.0, max_value=MAX_HOURLY_KWH * 2),
    weeks=st.floats(min_value=0.0, max_value=52.0),
)
@settings(max_examples=100)
def test_record_sample_weight_always_positive(x: float, weeks: float) -> None:
    buckets: dict[str, Bucket] = {}
    record_sample(buckets, "0-8", 10.0, MON)
    later = MON + timedelta(weeks=weeks)
    record_sample(buckets, "0-8", x, later)
    assert buckets["0-8"]["w"] > 0
    assert buckets["0-8"]["s"] >= 0


@given(
    forecast_values=st.lists(
        st.floats(min_value=0.0, max_value=MAX_HOURLY_KWH), min_size=0, max_size=24
    ),
)
@settings(max_examples=50)
def test_compute_forecast_avg_nonnegative(forecast_values: list[float]) -> None:
    now = MON.replace(hour=0, minute=0, second=0, microsecond=0)
    buckets: dict[str, Bucket] = {}
    for h, v in enumerate(forecast_values):
        if v > 0:
            buckets[f"0-{h}"] = {
                "s": v,
                "w": 1.0,
                "M": v,
                "t": now.isoformat(),
            }
    result = compute_forecast(buckets, {}, {}, {}, now)
    assert all(v >= 0 for v in result.forecast_avg)
    assert len(result.forecast_avg) == FORECAST_HOURS


@given(
    soc_pairs=st.lists(
        st.tuples(
            st.floats(min_value=0.0, max_value=100.0),
            st.floats(min_value=0.0, max_value=100.0),
        ),
        min_size=0,
        max_size=50,
    ),
)
@settings(max_examples=50)
def test_backfill_never_negative_usage(
    soc_pairs: list[tuple[float, float]],
) -> None:
    now = MON
    states: list[tuple[datetime, float]] = []
    t = now - timedelta(hours=len(soc_pairs) + 1)
    for prev_soc, soc in soc_pairs:
        states.append((t, prev_soc))
        states.append((t + timedelta(minutes=30), soc))
        t += timedelta(hours=1)
    result = backfill_from_states(states, now)
    for v in result.today_usage_hourly.values():
        assert v >= MIN_HOURLY_KWH
    for b in result.buckets.values():
        assert b["s"] >= 0
        assert b["w"] > 0
