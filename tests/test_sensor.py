"""Tests for the EV Flow usage forecast sensor."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.evflow.const import (
    BATTERY_CAPACITY_KWH,
    DOMAIN,
    FORECAST_HOURS,
    MAX_HOURLY_KWH,
    MIN_HOURLY_KWH,
)

SENSOR = "sensor.mock_title_usage_forecast"


async def _setup(hass: HomeAssistant, entry_data: dict) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _bucket_sums(hass: HomeAssistant) -> list[float]:
    entry_id = next(iter(hass.data[DOMAIN]))
    sensor = hass.data[DOMAIN][entry_id]
    return [b["s"] / b["w"] for b in sensor._buckets.values()]


async def test_forecast_sensor_created(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Sensor exists with 168-point forecast attributes."""
    await _setup(hass, entry_data)
    state = hass.states.get(SENSOR)
    assert state is not None
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert len(state.attributes["forecast_avg"]) == FORECAST_HOURS
    assert len(state.attributes["forecast_max"]) == FORECAST_HOURS


async def test_hourly_usage_recorded_in_bucket(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A 10% SOC drop within an hour records 10% of capacity as kWh."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()

    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()

    # Cross an hour boundary so the pending kWh is finalized into a bucket
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    sums = _bucket_sums(hass)
    assert any(s == pytest.approx(0.10 * BATTERY_CAPACITY_KWH) for s in sums)


async def test_custom_capacity_changes_recorded_kwh(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A custom battery_capacity_kwh option scales SOC-to-kWh conversion."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, options={"battery_capacity_kwh": 40.0}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    sums = _bucket_sums(hass)
    assert any(s == pytest.approx(0.10 * 40.0) for s in sums)


async def test_backfill_from_history(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Buckets are seeded from the battery sensor's recorder history."""
    from homeassistant.core import State

    now = dt_util.utcnow()
    states = [
        State(
            "sensor.enyaq_battery_level", "80", last_updated=now - timedelta(hours=2)
        ),
        State(
            "sensor.enyaq_battery_level", "70", last_updated=now - timedelta(hours=1)
        ),
    ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    sums = _bucket_sums(hass)
    assert any(s == pytest.approx(0.10 * BATTERY_CAPACITY_KWH) for s in sums)


async def test_backfill_service(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The evflow.backfill service re-seeds buckets from history."""
    from homeassistant.core import State

    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    assert hass.data[DOMAIN][entry_id]._buckets == {}

    now = dt_util.utcnow()
    states = [
        State(
            "sensor.enyaq_battery_level", "80", last_updated=now - timedelta(hours=2)
        ),
        State(
            "sensor.enyaq_battery_level", "70", last_updated=now - timedelta(hours=1)
        ),
    ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await hass.services.async_call(DOMAIN, "backfill", {}, blocking=True)

    sums = _bucket_sums(hass)
    assert any(s == pytest.approx(0.10 * BATTERY_CAPACITY_KWH) for s in sums)


async def test_charging_is_not_counted_as_usage(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A SOC increase (charging) records 0 usage, not a negative value."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "10")
    await hass.async_block_till_done()
    # 10% -> 90% in one hour is charging, not usage
    hass.states.async_set("sensor.enyaq_battery_level", "90")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    sums = _bucket_sums(hass)
    assert all(MIN_HOURLY_KWH <= s <= MAX_HOURLY_KWH for s in sums)
    assert all(s >= 0 for s in sums)

    sensor = hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))]
    assert all(v >= 0 for v in sensor._today_usage_hourly.values())
    attrs = hass.states.get("sensor.mock_title_usage_forecast").attributes
    elapsed = attrs["elapsed_hours"]
    assert all(v >= 0 for v in attrs["forecast_avg"][:elapsed])


async def test_backfill_aggregates_soc_steps_per_hour(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Multiple SOC steps within one hour form a single hourly sample."""
    from homeassistant.core import State

    # Pin the sample to a Monday: the day-type fill only propagates a
    # workday sample to workday buckets, so a weekend "now" would fail.
    hour_start = dt_util.utcnow().replace(hour=7, minute=0, second=0, microsecond=0)
    while hour_start.weekday() != 0:
        hour_start -= timedelta(days=1)
    states = [
        State(
            "sensor.enyaq_battery_level",
            "80",
            last_updated=hour_start + timedelta(minutes=10),
        ),
        State(
            "sensor.enyaq_battery_level",
            "75",
            last_updated=hour_start + timedelta(minutes=20),
        ),
        State(
            "sensor.enyaq_battery_level",
            "70",
            last_updated=hour_start + timedelta(minutes=30),
        ),
    ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    entry_id = next(iter(hass.data[DOMAIN]))
    buckets = hass.data[DOMAIN][entry_id]._buckets
    # Single sample bleeds to all 5 workdays at that hour
    h = hour_start.hour
    workday_buckets = [
        b
        for k, b in buckets.items()
        if k.endswith(f"-{h}") and k[0].isdigit() and int(k[0]) < 5
    ]
    assert len(workday_buckets) == 5
    for b in workday_buckets:
        assert b["s"] / b["w"] == pytest.approx(0.10 * BATTERY_CAPACITY_KWH)
        assert b["M"] == pytest.approx(0.10 * BATTERY_CAPACITY_KWH)


async def test_sparse_history_falls_back_to_global_avg(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With little history, empty buckets use the global average, not 0."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    state = hass.states.get(SENSOR)
    avg = state.attributes["forecast_avg"]
    expected = round(0.10 * BATTERY_CAPACITY_KWH, 2)
    # Workday hours blend to the sample value; weekend hours stay 0
    assert expected in avg
    assert 0.0 in avg


async def test_backfill_specific_wins_daytype_fills_gaps(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Buckets with >= MIN_SAMPLES keep their own value; others get day-type fill."""
    from homeassistant.core import State

    base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    monday = base
    while monday.weekday() != 0:
        monday += timedelta(days=1)
    tuesday = monday + timedelta(days=1)
    h = monday.hour
    states = []
    # 3 Mondays at 7.7 kWh and 3 Tuesdays at 15.4 kWh in the same hour
    for w in range(3):
        mon = monday - timedelta(weeks=w)
        tue = tuesday - timedelta(weeks=w)
        states += [
            State(
                "sensor.enyaq_battery_level",
                "80",
                last_updated=mon - timedelta(minutes=30),
            ),
            State("sensor.enyaq_battery_level", "70", last_updated=mon),
            State(
                "sensor.enyaq_battery_level",
                "80",
                last_updated=tue - timedelta(minutes=30),
            ),
            State("sensor.enyaq_battery_level", "60", last_updated=tue),
        ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    entry_id = next(iter(hass.data[DOMAIN]))
    buckets = hass.data[DOMAIN][entry_id]._buckets
    monday_bucket = buckets[f"0-{h}"]
    # Monday has 3 samples: keeps its own value, not blended
    assert monday_bucket["w"] == 3.0
    assert monday_bucket["s"] / monday_bucket["w"] == pytest.approx(7.7)
    # Wednesday has no own samples: filled from workday day-type profile
    wednesday_bucket = buckets[f"2-{h}"]
    daytype_avg = (7.7 + 15.4) / 2
    assert wednesday_bucket["s"] / wednesday_bucket["w"] == pytest.approx(daytype_avg)
    assert wednesday_bucket["w"] == 0.5


async def test_backfill_min_samples_threshold(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A weekday-hour with fewer than MIN_SAMPLES falls back to day-type."""
    from homeassistant.core import State

    hour_start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    monday = hour_start
    while monday.weekday() != 0:
        monday += timedelta(days=1)
    h = monday.hour
    states = [
        State(
            "sensor.enyaq_battery_level",
            "80",
            last_updated=monday - timedelta(minutes=30),
        ),
        State("sensor.enyaq_battery_level", "70", last_updated=monday),  # only 1 sample
    ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    entry_id = next(iter(hass.data[DOMAIN]))
    bucket = hass.data[DOMAIN][entry_id]._buckets[f"0-{h}"]
    assert bucket["w"] == 0.5  # day-type fill, not the single sample


async def test_backfill_max_is_clamped_too(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """forecast_max never goes negative even if history contains charging jumps."""
    from homeassistant.core import State

    now = dt_util.utcnow()
    states = [
        State(
            "sensor.enyaq_battery_level", "20", last_updated=now - timedelta(minutes=50)
        ),
        State(
            "sensor.enyaq_battery_level", "90", last_updated=now - timedelta(minutes=40)
        ),
    ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    state = hass.states.get(SENSOR)
    assert all(v >= 0 for v in state.attributes["forecast_max"])
    assert all(v >= 0 for v in state.attributes["forecast_avg"])


async def test_live_updates_anchor_day_total(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Crossing midnight records the day's total into day_totals."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()

    # Jump past midnight so the hour boundary closes the day
    now = dt_util.utcnow()
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=5, second=0, microsecond=0
    )
    async_fire_time_changed(hass, tomorrow)
    await hass.async_block_till_done()

    totals = hass.states.get(SENSOR).attributes["day_totals"]
    wd = (now - timedelta(hours=1)).weekday()
    assert str(wd) in totals
    assert totals[str(wd)] == pytest.approx(0.10 * BATTERY_CAPACITY_KWH)


async def test_day_max_tracked(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """day_max holds the worst observed daily total per weekday."""
    from homeassistant.core import State

    base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    monday = base
    while monday.weekday() != 0:
        monday += timedelta(days=1)
    states = []
    # 3 Mondays: two at 7.7 kWh, one at 15.4 kWh (worst case)
    for w, drop in enumerate([10, 10, 20]):
        mon = monday - timedelta(weeks=w)
        states += [
            State(
                "sensor.enyaq_battery_level",
                "80",
                last_updated=mon - timedelta(minutes=30),
            ),
            State("sensor.enyaq_battery_level", str(80 - drop), last_updated=mon),
        ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    attrs = hass.states.get(SENSOR).attributes
    assert attrs["day_max"]["0"] == pytest.approx(0.20 * BATTERY_CAPACITY_KWH)
    assert attrs["day_totals"]["0"] == pytest.approx((7.7 + 7.7 + 15.4) / 3, abs=0.01)


async def test_forecast_day_sums_match_day_totals(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Each forecast day's avg sums to the weekday's day_totals anchor."""
    from homeassistant.core import State

    base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    monday = base
    while monday.weekday() != 0:
        monday += timedelta(days=1)
    states = []
    for w in range(3):
        mon = monday - timedelta(weeks=w)
        states += [
            State(
                "sensor.enyaq_battery_level",
                "80",
                last_updated=mon - timedelta(minutes=30),
            ),
            State("sensor.enyaq_battery_level", "70", last_updated=mon),
        ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    attrs = hass.states.get(SENSOR).attributes
    start = attrs["forecast_start"]
    # Day segments are midnight-aligned (UTC), not 24h slices from start.
    from datetime import datetime as dt_cls

    start_dt = dt_cls.fromisoformat(start)
    midnight = (start_dt + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    h0 = max(1, int((midnight - start_dt).total_seconds() // 3600))
    segments = [(0, h0)] + [
        (h0 + (d - 1) * 24, min(h0 + d * 24, len(attrs["forecast_avg"])))
        for d in range(1, 8)
        if h0 + (d - 1) * 24 < len(attrs["forecast_avg"])
    ]
    for a, b in segments:
        if (start_dt + timedelta(hours=a)).weekday() == 0:
            day_sum = sum(attrs["forecast_avg"][a:b])
            assert day_sum == pytest.approx(attrs["day_totals"]["0"], abs=0.05)
            break
    else:
        raise AssertionError("no Monday segment in forecast")


async def test_three_mondays_update_rule_no_anchor(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Three Mondays, one trip each: 10 kWh @ 10:00, 10 @ 12:00, 12 @ 14:00.

    Raw update rule only (no anchoring): each (weekday, hour) bucket holds a
    single sample with w=1, so the bucket-derived Monday forecast sums to
    32 kWh, while the decayed per-day average in day_totals is ~10.78 kWh.
    """
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensor = hass.data[DOMAIN][entry.entry_id]

    # 2026-01-05, -12, -19 are consecutive Mondays
    mondays = [
        datetime(2026, 1, 5, tzinfo=UTC),
        datetime(2026, 1, 12, tzinfo=UTC),
        datetime(2026, 1, 19, tzinfo=UTC),
    ]
    trips = [(10, 10.0), (12, 10.0), (14, 12.0)]
    for mon, (hour, kwh) in zip(mondays, trips):
        # Hour boundary right after the trip hour finalizes the sample
        sensor._record(f"0-{hour}", kwh, mon + timedelta(hours=hour + 1))
        # Midnight UTC closes the day exactly one week after the previous one
        sensor._record_day_total(0, kwh, mon + timedelta(days=1))
        sensor._record_day_max(0, kwh, mon + timedelta(days=1))

    # Each bucket saw exactly one sample: no decay applied, w = 1
    for hour, kwh in [(10, 10.0), (12, 10.0), (14, 12.0)]:
        b = sensor._buckets[f"0-{hour}"]
        assert b["s"] == kwh
        assert b["w"] == 1.0
        assert b["M"] == kwh

    # Decayed daily average over the three Mondays (one-week spacing):
    # s = 10*lambda^2 + 10*lambda + 12, w = lambda^2 + lambda + 1
    lam = 0.5**0.25
    expected_s = 10 * lam**2 + 10 * lam + 12
    expected_w = lam**2 + lam + 1
    dt = sensor._day_totals[0]
    assert dt["s"] == pytest.approx(expected_s)
    assert dt["w"] == pytest.approx(expected_w)
    assert dt["s"] / dt["w"] == pytest.approx(10.78, abs=0.01)  # decayed Monday average

    # Worst-case day: the 12 kWh Monday dominates the decayed max
    assert sensor._day_max[0]["M"] == 12.0

    # Raw (unanchored) Monday forecast from the buckets: 10 + 10 + 12
    monday_avg = [0.0] * 24
    for hour, kwh in [(10, 10.0), (12, 10.0), (14, 12.0)]:
        b = sensor._buckets[f"0-{hour}"]
        monday_avg[hour] = b["s"] / b["w"]
    assert sum(monday_avg) == 32.0

    # With anchoring applied (_refresh), that Monday day is rescaled to the
    # decayed daily average instead; day segments are midnight-aligned (UTC)
    sensor._refresh()
    attrs = sensor._attr_extra_state_attributes
    start = datetime.fromisoformat(attrs["forecast_start"])
    avg = attrs["forecast_avg"]
    midnight = (start + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    h0 = max(1, int((midnight - start).total_seconds() // 3600))
    segments = [(0, h0)] + [
        (h0 + (d - 1) * 24, min(h0 + d * 24, len(avg)))
        for d in range(1, 8)
        if h0 + (d - 1) * 24 < len(avg)
    ]
    for a, b in segments:
        if (start + timedelta(hours=a)).weekday() == 0:
            day_sum = sum(avg[a:b])
            assert day_sum == pytest.approx(dt["s"] / dt["w"], abs=0.15)
            break
    else:
        raise AssertionError("no Monday segment in forecast")


async def test_charge_plan_sensor_created(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The charge plan sensor exists next to the forecast sensor."""
    await _setup(hass, entry_data)
    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state is not None
    assert "charge_plan" in state.attributes
    assert "windows" in state.attributes
    # SOC above target and no forecast trips: nothing to charge
    hass.states.async_set("sensor.enyaq_battery_level", "95")
    await hass.async_block_till_done()
    entry_id = next(iter(hass.data[DOMAIN]))
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.mock_title_charge_plan").state == "none"


async def test_charge_plan_follows_forecast(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With a forecast trip and prices set, the plan schedules charging."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.energi_data_service", "1.5")
    hass.states.async_set("sensor.enyaq_battery_level", "40")
    await hass.async_block_till_done()

    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    windows_sensor = hass.data[DOMAIN][f"{entry_id}_windows"]
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]

    # Inject a trip into tomorrow's calendar day and refresh all sensors
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    trip = now + timedelta(hours=30)
    forecast._record(f"{trip.weekday()}-{trip.hour}", 15.0, trip + timedelta(hours=1))
    forecast._day_max[trip.weekday()] = {"M": 30.0, "t": now.isoformat()}
    forecast._refresh()
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    windows_sensor._recalc()
    windows_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state.state != "none"
    assert any(v > 0 for v in state.attributes["charge_plan"])
    assert state.attributes["windows"]


async def test_hourly_prices_from_eds_raw_entries() -> None:
    """EDS raw entries use hour/price keys and must map to the right hours."""
    from types import SimpleNamespace

    from custom_components.evflow.sensor import _hourly_prices

    start = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    raw = [
        {"hour": "2026-12-11T13:00:00+01:00", "price": 1.5},  # 12:00 UTC
        {"hour": "2026-12-11T15:00:00+01:00", "price": 2.5},  # 14:00 UTC
    ]
    state = SimpleNamespace(state="1.1", attributes={"raw_today": raw})
    prices = _hourly_prices(state, 4, start)
    assert prices[0] == 2.5  # current hour 14:00 UTC
    assert prices[1] == 1.1  # 15:00 UTC not in series -> flat fallback
    assert prices[2] == 1.1


async def test_hourly_prices_merge_raw_and_carnot_forecast() -> None:
    """raw_today/tomorrow cover the near term, the forecast attr the tail."""
    from types import SimpleNamespace

    from custom_components.evflow.sensor import _hourly_prices

    start = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    attrs = {
        "raw_today": [{"hour": "2026-12-11T15:00:00+01:00", "price": 2.5}],  # 14:00 UTC
        # Carnot forecast: starts next day 00:00 local = 23:00 UTC today
        "forecast": [
            {"hour": "2026-12-12T00:00:00+01:00", "price": -0.02},  # 23:00 UTC
            {"hour": "2026-12-12T01:00:00+01:00", "price": -0.04},  # 00:00 UTC next day
        ],
    }
    state = SimpleNamespace(state="1.1", attributes=attrs)
    prices = _hourly_prices(state, 12, start)
    assert prices[0] == 2.5  # 14:00 UTC from raw_today
    # negative spot clamps at 0, then surcharge 0.05 is added to forecast hours
    assert prices[9] == 0.05
    assert prices[10] == 0.05
    assert prices[1] == 1.1  # gap hour -> flat current price


async def test_hourly_prices_add_tariff_to_carnot_forecast() -> None:
    """Carnot forecast is raw spot: VAT on spot + tariff (incl. VAT) + surcharge."""
    from types import SimpleNamespace

    from custom_components.evflow.sensor import _hourly_prices

    start = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    attrs = {
        "forecast": [
            {"hour": "2026-12-12T00:00:00+01:00", "price": -0.02}
        ],  # 23:00 UTC
        "tariffs": {"tariffs": {"0": 0.13, "23": 0.4}},  # local hour-of-day tariff
    }
    state = SimpleNamespace(state="1.1", attributes=attrs)
    prices = _hourly_prices(state, 12, start)
    # 23:00 UTC today == 00:00 local -> spot -0.02 clamped to 0, then
    # 0 * 1.25 (VAT) + tariff 0.13 (already VAT-inclusive) + surcharge 0.05
    assert prices[9] == 0.18


async def test_bucket_key_normalizes_timezone(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Local-time and UTC timestamps for the same instant share a bucket."""

    from custom_components.evflow.forecast import bucket_key as _bucket_key

    utc = datetime(2026, 12, 14, 8, 30, tzinfo=UTC)  # a Monday 08:30 UTC
    local = utc.astimezone(dt_util.get_time_zone("Europe/Copenhagen"))
    assert _bucket_key(utc) == _bucket_key(local) == "0-8"


async def test_forgetting_factor_decays_old_samples(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A sample from 8 weeks ago weighs half as much (4-week half-life)."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    # Same bucket 8 weeks later: first sample's weight should be ~0.25
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(weeks=8, minutes=65))
    await hass.async_block_till_done()

    entry_id = next(iter(hass.data[DOMAIN]))
    sensor = hass.data[DOMAIN][entry_id]
    lam = 0.5**0.25  # LAMBDA_PER_WEEK
    for b in sensor._buckets.values():
        assert b["w"] == pytest.approx(lam**8 + 1.0)


async def test_horizon_starts_at_midnight_with_elapsed_actuals(
    hass: HomeAssistant, entry_data: dict) -> None:
    """forecast_start is today's UTC midnight; elapsed hours carry actuals."""
    from homeassistant.core import State

    now = dt_util.utcnow()
    hour_start = now.replace(minute=0, second=0, microsecond=0)
    states = [
        State(
            "sensor.enyaq_battery_level",
            "80",
            last_updated=hour_start - timedelta(minutes=30),
        ),
        State(
            "sensor.enyaq_battery_level",
            "70",
            last_updated=hour_start - timedelta(minutes=10),
        ),
    ]
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        new=lambda *a, **k: {"sensor.enyaq_battery_level": states},
    ):
        await _setup(hass, entry_data)

    attrs = hass.states.get(SENSOR).attributes
    start = datetime.fromisoformat(attrs["forecast_start"])
    assert start.hour == 0 and start.minute == 0  # UTC midnight
    assert attrs["elapsed_hours"] == now.hour
    # the elapsed hour with the 10% drop shows the actual 7.7 kWh
    h = (hour_start - timedelta(minutes=10)).hour
    assert attrs["forecast_avg"][h] == pytest.approx(0.10 * BATTERY_CAPACITY_KWH)
    # the horizon is a whole number of days: it ends on a midnight too, so
    # the last predicted day is complete, never a half day
    assert len(attrs["forecast_avg"]) == FORECAST_HOURS
    assert FORECAST_HOURS % 24 == 0
    end = start + timedelta(hours=FORECAST_HOURS)
    assert end.hour == 0 and end.minute == 0


async def test_elapsed_actuals_scale_down_remaining_day(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Elapsed hours count as-is towards the day total; only the remaining
    hours are scaled to (weekday average - already driven). Driving the whole
    average day already predicts no extra trip for the rest of the day."""
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensor = hass.data[DOMAIN][entry.entry_id]

    # Freeze "now" at 2026-12-11 15:00 UTC -> elapsed = 15
    now = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
    wd = now.weekday()
    with patch("custom_components.evflow.sensor.dt_util.utcnow", return_value=now):
        # Buckets for today's weekday: predicted trips at 18:00 (10 kWh), 19:00 (6)
        sensor._record(f"{wd}-18", 10.0, now)
        sensor._record(f"{wd}-19", 6.0, now)
        # Average day total for this weekday: 30 kWh
        sensor._record_day_total(wd, 30.0, now)
        sensor._record_day_max(wd, 30.0, now)
        # Already drove 24.4 kWh in the elapsed hours 0..14
        sensor._today_usage_hourly = {5: 9.96, 6: 2.49, 13: 4.98, 14: 6.97}
        sensor._refresh()
        attrs = sensor._attr_extra_state_attributes
        avg = attrs["forecast_avg"]

        # elapsed hours are actuals, not rescaled
        assert avg[5] == 9.96 and avg[14] == 6.97
        # remaining hours scaled by (30 - 24.4) / (10 + 6) = 0.35
        assert avg[18] == pytest.approx(3.5)
        assert avg[19] == pytest.approx(2.1)
        # whole day still sums to the weekday average
        assert sum(avg[0:24]) == pytest.approx(30.0, abs=0.05)

        # Already drove more than the average day -> no extra trip predicted
        sensor._today_usage_hourly = {h: 3.0 for h in range(15)}  # 45 kWh > 30
        sensor._refresh()
        avg = sensor._attr_extra_state_attributes["forecast_avg"]
        assert all(v == 0.0 for v in avg[15:24])
        assert avg[5] == 3.0  # elapsed actuals untouched


async def test_charge_plan_sensor_lp_option(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With planner=lp the charge plan sensor uses the windowed LP planner."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data,
        options={"planner": "lp", "target_soc": 80.0, "min_soc": 20.0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state is not None
    assert state.attributes["planner"] == "lp"
    assert isinstance(state.attributes["charge_plan"], list)


async def test_charge_plan_lp_attributes_are_plain_floats(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """LP plan attributes must contain plain floats, never numpy scalars."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data,
        options={"planner": "lp", "target_soc": 80.0, "min_soc": 20.0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.energi_data_service", "1.5")
    hass.states.async_set("sensor.enyaq_battery_level", "40")
    await hass.async_block_till_done()

    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    windows_sensor = hass.data[DOMAIN][f"{entry_id}_windows"]
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    trip = now + timedelta(hours=30)
    forecast._record(f"{trip.weekday()}-{trip.hour}", 15.0, trip + timedelta(hours=1))
    forecast._day_max[trip.weekday()] = {"M": 30.0, "t": now.isoformat()}
    forecast._refresh()
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    windows_sensor._recalc()
    windows_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    attrs = hass.states.get("sensor.mock_title_charge_plan").attributes
    assert attrs["planner"] == "lp", "LP must not fall back to heuristic here"
    assert any(v > 0 for v in attrs["charge_plan"]), "expected a non-empty plan"
    assert all(type(v) is float for v in attrs["charge_plan"])
    assert all(type(v) is float for v in attrs["soc_projection"])
    assert attrs["windows"], "expected windows"
    assert all(type(w["kwh"]) is float for w in attrs["windows"])


async def test_lp_plan_reports_window_spans_as_windows(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With planner=lp, sensor.charge_plan windows are the day-anchored charge
    windows (win_spans), not the LP's contiguous charge blocks."""
    from custom_components.evflow.const import DEPARTURE_LEAD

    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data,
        options={"planner": "lp", "target_soc": 80.0, "min_soc": 20.0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    attrs = hass.states.get("sensor.mock_title_charge_plan").attributes
    assert attrs["planner"] == "lp"
    start = datetime.fromisoformat(attrs["forecast_start"])
    for w in attrs["windows"]:
        a = datetime.fromisoformat(w["start"])
        b = datetime.fromisoformat(w["end"])
        # window starts on an hour boundary, ends 30 min before an hour
        assert a.minute == 0 and a.second == 0
        assert (b + DEPARTURE_LEAD).minute == 0
        assert a >= start


# ---------------------------------------------------------------------------
# Error-handling path tests (Issue #5)
# ---------------------------------------------------------------------------


async def test_hourly_prices_malformed_entries() -> None:
    """Malformed price entries are skipped, not crashing the parser."""
    from types import SimpleNamespace

    from custom_components.evflow.sensor import _hourly_prices

    start = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    attrs = {
        "raw_today": [
            {"hour": "2026-12-11T15:00:00+01:00", "price": "abc"},  # non-numeric
            {"hour": "2026-12-11T16:00:00+01:00"},  # missing price key
            {"price": 2.5},  # missing hour -> sequential
            None,  # not a dict, not a number
            1.8,  # plain number
        ],
    }
    state = SimpleNamespace(state="1.1", attributes=attrs)
    prices = _hourly_prices(state, 4, start)
    assert len(prices) == 4
    assert all(p >= 0.0 for p in prices)


async def test_hourly_prices_invalid_state() -> None:
    """A non-numeric state falls back to 0.0 current price."""
    from types import SimpleNamespace

    from custom_components.evflow.sensor import _hourly_prices

    start = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    state = SimpleNamespace(state="unavailable", attributes={})
    prices = _hourly_prices(state, 3, start)
    assert prices == [0.0, 0.0, 0.0]


async def test_backfill_recorder_failure(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Recorder raising an exception logs a warning and leaves buckets empty."""
    with patch(
        "homeassistant.components.recorder.history.state_changes_during_period",
        side_effect=RuntimeError("recorder down"),
    ):
        await _setup(hass, entry_data)

    state = hass.states.get(SENSOR)
    assert state is not None
    entry_id = next(iter(hass.data[DOMAIN]))
    assert hass.data[DOMAIN][entry_id]._buckets == {}


async def test_soc_unknown_state_ignored(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """SOC going to 'unknown' does not corrupt pending kWh."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "unknown")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    sums = _bucket_sums(hass)
    assert any(s == pytest.approx(0.10 * BATTERY_CAPACITY_KWH) for s in sums)


async def test_charge_plan_sensor_unparseable_soc(
    hass: HomeAssistant, entry_data: dict,
) -> None:
    """Unparseable SOC state falls back to min_soc in the charge plan."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "not-a-number")
    await hass.async_block_till_done()
    entry_id = next(iter(hass.data[DOMAIN]))
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state is not None
    assert isinstance(state.attributes["charge_plan"], list)


async def test_load_state_new_format(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """async_added_to_hass loads new-format dict buckets/day_totals/day_max
    from the Store."""
    from custom_components.evflow.sensor import EvFlowUsageForecastSensor

    stored = {
        "buckets": {"0-8": {"s": 10.0, "w": 2.0, "t": "2026-01-05T08:00:00+00:00"}},
        "day_totals": {"0": {"s": 12.0, "w": 3.0, "t": "2026-01-05T00:00:00+00:00"}},
        "day_max": {"0": {"M": 15.0, "t": "2026-01-05T00:00:00+00:00"}},
    }

    async def fake_load(self):
        return stored

    with (
        patch.object(Store, "async_load", new=fake_load),
        patch.object(
            EvFlowUsageForecastSensor, "_backfill_from_history", new=AsyncMock()
        ),
    ):
        await _setup(hass, entry_data)

    entry_id = next(iter(hass.data[DOMAIN]))
    sensor = hass.data[DOMAIN][entry_id]
    assert sensor._buckets["0-8"]["s"] == 10.0
    assert sensor._day_totals[0]["s"] == 12.0
    assert sensor._day_totals[0]["w"] == 3.0
    assert sensor._day_max[0]["M"] == 15.0


async def test_load_state_legacy_float_format(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Legacy plain-float day_totals/day_max are wrapped into the new format."""
    from custom_components.evflow.sensor import EvFlowUsageForecastSensor

    stored = {"day_totals": {"0": 12.5}, "day_max": {"1": 20.0}}

    async def fake_load(self):
        return stored

    with (
        patch.object(Store, "async_load", new=fake_load),
        patch.object(
            EvFlowUsageForecastSensor, "_backfill_from_history", new=AsyncMock()
        ),
    ):
        await _setup(hass, entry_data)

    entry_id = next(iter(hass.data[DOMAIN]))
    sensor = hass.data[DOMAIN][entry_id]
    assert sensor._day_totals[0]["s"] == 12.5
    assert sensor._day_totals[0]["w"] == 1.0
    assert sensor._day_max[1]["M"] == 20.0


async def test_load_state_empty_storage(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """No persisted data in the Store restores to empty dicts."""
    from custom_components.evflow.sensor import EvFlowUsageForecastSensor

    with (
        patch.object(Store, "async_load", new=AsyncMock(return_value=None)),
        patch.object(
            EvFlowUsageForecastSensor, "_backfill_from_history", new=AsyncMock()
        ),
    ):
        await _setup(hass, entry_data)

    entry_id = next(iter(hass.data[DOMAIN]))
    sensor = hass.data[DOMAIN][entry_id]
    assert sensor._buckets == {}
    assert sensor._day_totals == {}
    assert sensor._day_max == {}


async def test_save_state_persists_buckets_to_store(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """_save_state writes buckets/day_totals/day_max to the Store."""
    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    sensor = hass.data[DOMAIN][entry_id]
    sensor._record("0-8", 7.7, dt_util.utcnow())
    sensor._record_day_total(0, 7.7, dt_util.utcnow())
    sensor._record_day_max(0, 7.7, dt_util.utcnow())
    await sensor._save_state()
    await hass.async_block_till_done()

    data = await sensor._store.async_load()
    assert data["buckets"]["0-8"]["s"] == 7.7
    assert data["day_totals"]["0"]["s"] == 7.7
    assert data["day_max"]["0"]["M"] == 7.7


async def test_buckets_not_in_state_attributes(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Raw buckets are not exposed in entity attributes (recorder noise)."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "80")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.enyaq_battery_level", "70")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=65))
    await hass.async_block_till_done()

    attrs = hass.states.get(SENSOR).attributes
    assert "buckets" not in attrs
    assert "forecast_avg" in attrs
    assert "day_totals" in attrs


async def test_prev_soc_initialized_from_battery_state_at_setup(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A valid battery sensor state at setup time seeds _prev_soc."""
    hass.states.async_set("sensor.enyaq_battery_level", "65")
    await hass.async_block_till_done()
    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    assert hass.data[DOMAIN][entry_id]._prev_soc == 65.0


async def test_hourly_prices_skips_malformed_hour() -> None:
    """A price entry with an unparseable hour timestamp is silently skipped."""
    from types import SimpleNamespace

    from custom_components.evflow.sensor import _hourly_prices

    start = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    raw = [
        {"hour": "not-a-date", "price": 9.9},
        {"hour": "2026-12-11T15:00:00+01:00", "price": 2.5},  # 14:00 UTC
    ]
    state = SimpleNamespace(state="1.1", attributes={"raw_today": raw})
    prices = _hourly_prices(state, 2, start)
    assert prices[0] == 2.5
    assert prices[1] == 1.1


async def test_charge_plan_none_when_forecast_empty(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With an empty forecast_avg the charge plan sensor reports none."""
    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]
    forecast._attr_extra_state_attributes = {}
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state.state == "none"
    assert state.attributes["charge_plan"] == []
    assert state.attributes["windows"] == []
    assert state.attributes["next_charge_start"] is None


async def test_charge_plan_lp_falls_back_to_heuristic_on_runtime_error(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """When the LP planner raises RuntimeError the sensor falls back to the
    heuristic planner instead of failing."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data,
        options={"planner": "lp", "target_soc": 80.0, "min_soc": 20.0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.energi_data_service", "1.5")
    hass.states.async_set("sensor.enyaq_battery_level", "40")
    await hass.async_block_till_done()

    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    windows_sensor = hass.data[DOMAIN][f"{entry_id}_windows"]
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    trip = now + timedelta(hours=30)
    forecast._record(f"{trip.weekday()}-{trip.hour}", 15.0, trip + timedelta(hours=1))
    forecast._refresh()
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    windows_sensor._recalc()
    windows_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    with patch(
        "custom_components.evflow.sensor.plan_charge_lp",
        side_effect=RuntimeError("LP infeasible"),
    ):
        plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state.attributes["planner"] == "heuristic"
    assert state.state != "none"
    assert any(v > 0 for v in state.attributes["charge_plan"])


# ---------------------------------------------------------------------------
# Charge windows sensor tests (Issue #21)
# ---------------------------------------------------------------------------


async def test_charge_windows_sensor_created(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """sensor.charge_windows exists and exposes windows / next_window_start."""
    from custom_components.evflow.planner import window_spans

    await _setup(hass, entry_data)
    state = hass.states.get("sensor.mock_title_charge_windows")
    assert state is not None
    assert "windows" in state.attributes
    assert "next_window_start" in state.attributes

    attrs = hass.states.get(SENSOR).attributes
    start = datetime.fromisoformat(attrs["forecast_start"])
    expected = window_spans(start, attrs["forecast_avg"], attrs["elapsed_hours"])
    expected_windows = [
        {
            "start": (start + timedelta(hours=w0)).isoformat(),
            "end": (start + timedelta(hours=w1)).isoformat(),
        }
        for w0, w1 in expected
    ]
    assert state.attributes["windows"] == expected_windows
    assert state.attributes["next_window_start"] == expected_windows[0]["start"]
    assert state.state == expected_windows[0]["start"]


async def test_charge_windows_follows_forecast_trips(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The windows sensor recomputes its spans from the current forecast:
    two trips on one day split the merged window into separate spans."""
    from custom_components.evflow.planner import window_spans

    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    windows_sensor = hass.data[DOMAIN][f"{entry_id}_windows"]

    # Freeze "now" at 2026-12-11 15:00 UTC (elapsed = 15, horizon starts at
    # midnight): trips at hours 30 and 32 both land in the Dec-12 segment.
    now = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
    with patch("custom_components.evflow.sensor.dt_util.utcnow", return_value=now):
        for h in (30, 32):
            trip = now.replace(hour=0) + timedelta(hours=h)
            forecast._record(
                f"{trip.weekday()}-{trip.hour}", 15.0, trip + timedelta(hours=1)
            )
        forecast._refresh()
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    windows_sensor._recalc()
    windows_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    state = hass.states.get("sensor.mock_title_charge_windows")
    fattrs = hass.states.get(SENSOR).attributes
    start = datetime.fromisoformat(fattrs["forecast_start"])
    spans = window_spans(start, fattrs["forecast_avg"], fattrs["elapsed_hours"])
    expected = [
        {
            "start": (start + timedelta(hours=w0)).isoformat(),
            "end": (start + timedelta(hours=w1)).isoformat(),
        }
        for w0, w1 in spans
    ]
    # the two same-day trips split the horizon into two windows
    assert len(spans) == 2
    assert state.state != "none"
    assert state.attributes["windows"] == expected
    assert state.attributes["next_window_start"] == expected[0]["start"]


async def test_charge_windows_none_when_forecast_empty(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With an empty forecast the windows sensor reports none and no windows."""
    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    windows_sensor = hass.data[DOMAIN][f"{entry_id}_windows"]
    forecast._attr_extra_state_attributes = {}
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    windows_sensor._recalc()
    windows_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.mock_title_charge_windows")
    assert state.state == "none"
    assert state.attributes["windows"] == []
    assert state.attributes["next_window_start"] is None


async def test_plan_sensor_consumes_windows_sensor_attrs(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The plan sensor charges only inside the spans published by the
    charge-windows sensor — patch those attrs and the plan follows them."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.energi_data_service", "1.5")
    hass.states.async_set("sensor.enyaq_battery_level", "40")
    await hass.async_block_till_done()

    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    windows_sensor = hass.data[DOMAIN][f"{entry_id}_windows"]
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    trip = now + timedelta(hours=30)
    forecast._record(f"{trip.weekday()}-{trip.hour}", 15.0, trip + timedelta(hours=1))
    forecast._day_max[trip.weekday()] = {"M": 30.0, "t": now.isoformat()}
    forecast._refresh()
    forecast.async_write_ha_state()
    await hass.async_block_till_done()

    fattrs = hass.states.get(SENSOR).attributes
    start = datetime.fromisoformat(fattrs["forecast_start"])
    # Restrict the published windows to hours 40..50 of the horizon
    custom = [
        {
            "start": (start + timedelta(hours=40)).isoformat(),
            "end": (start + timedelta(hours=50)).isoformat(),
        }
    ]
    windows_sensor._attr_extra_state_attributes = {
        "forecast_start": fattrs["forecast_start"],
        "windows": custom,
        "next_window_start": custom[0]["start"],
    }
    windows_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    assert plan_sensor._window_spans(start) == [(40, 50)]

    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.mock_title_charge_plan")
    assert any(v > 0 for v in state.attributes["charge_plan"])
    for i, v in enumerate(state.attributes["charge_plan"]):
        if v > 0:
            assert 40 <= i < 50, f"charged outside the published window at hour {i}"


async def test_plan_sensor_recalc_never_calls_window_spans(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The plan path must not call window_spans() — windows come from the
    charge-windows sensor's attributes only."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.energi_data_service", "1.5")
    hass.states.async_set("sensor.enyaq_battery_level", "40")
    await hass.async_block_till_done()
    entry_id = next(iter(hass.data[DOMAIN]))
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]

    with patch(
        "custom_components.evflow.sensor.window_spans",
        side_effect=AssertionError("plan path called window_spans"),
    ):
        plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.mock_title_charge_plan")
    assert state is not None
    assert isinstance(state.attributes["charge_plan"], list)


# ---------------------------------------------------------------------------
# Test charging window (evflow.test_charge service)
# ---------------------------------------------------------------------------

PLAN_SENSOR = "sensor.mock_title_charge_plan"


def _test_windows(hass: HomeAssistant) -> list[dict]:
    """Test windows currently published in the charge plan's attributes."""
    state = hass.states.get(PLAN_SENSOR)
    return [w for w in state.attributes.get("windows") or [] if w.get("test")]


async def test_test_charge_service_injects_window(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The service raises the covered hours and adds a marked test window."""
    await _setup(hass, entry_data)
    # SOC above target: the normal plan never charges, so any charge now
    # comes from the test window alone.
    hass.states.async_set("sensor.enyaq_battery_level", "95")
    await hass.async_block_till_done()
    entry_id = next(iter(hass.data[DOMAIN]))
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]

    await hass.services.async_call(
        DOMAIN,
        "test_charge",
        {"kwh": 2.5, "duration_minutes": 10},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(PLAN_SENSOR)
    windows = _test_windows(hass)
    assert len(windows) == 1
    window = windows[0]
    assert window["kwh"] == 2.5
    start = datetime.fromisoformat(window["start"])
    end = datetime.fromisoformat(window["end"])
    assert end - start == timedelta(minutes=10)
    assert abs((start - dt_util.utcnow()).total_seconds()) < 60

    # The current hour's planned kWh is raised to at least the test energy.
    fs = datetime.fromisoformat(state.attributes["forecast_start"])
    idx = int((dt_util.utcnow() - fs).total_seconds() // 3600)
    assert state.attributes["charge_plan"][idx] >= 2.5
    assert state.attributes["next_charge_start"] == window["start"]

    # The overlay survives plan recalculations while the window is active.
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    assert len(_test_windows(hass)) == 1
    state = hass.states.get(PLAN_SENSOR)
    assert state.attributes["charge_plan"][idx] >= 2.5


async def test_test_charge_service_defaults(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Untargeted call with no fields uses 1 kWh over 10 minutes."""
    await _setup(hass, entry_data)
    await hass.services.async_call(DOMAIN, "test_charge", {}, blocking=True)
    await hass.async_block_till_done()

    windows = _test_windows(hass)
    assert len(windows) == 1
    assert windows[0]["kwh"] == 1.0
    start = datetime.fromisoformat(windows[0]["start"])
    end = datetime.fromisoformat(windows[0]["end"])
    assert end - start == timedelta(minutes=10)


async def test_test_charge_window_expires(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """When the window expires the overlay drops and the plan reverts."""
    await _setup(hass, entry_data)
    hass.states.async_set("sensor.enyaq_battery_level", "95")
    await hass.async_block_till_done()
    entry_id = next(iter(hass.data[DOMAIN]))
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]

    await hass.services.async_call(
        DOMAIN, "test_charge", {"kwh": 3.0}, blocking=True
    )
    await hass.async_block_till_done()
    state = hass.states.get(PLAN_SENSOR)
    fs = datetime.fromisoformat(state.attributes["forecast_start"])
    idx = int((dt_util.utcnow() - fs).total_seconds() // 3600)
    assert state.attributes["charge_plan"][idx] >= 3.0
    end = datetime.fromisoformat(_test_windows(hass)[0]["end"])

    # Recalculations before expiry keep the overlay.
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    assert _test_windows(hass)

    # The expiry timer drops it and republishes the plain plan.
    async_fire_time_changed(hass, end + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert _test_windows(hass) == []
    state = hass.states.get(PLAN_SENSOR)
    assert state.attributes["charge_plan"][idx] < 3.0


async def test_test_charge_replaces_active_window(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A second call replaces the window and cancels the old expiry timer."""
    await _setup(hass, entry_data)
    await hass.services.async_call(
        DOMAIN,
        "test_charge",
        {"kwh": 1.0, "duration_minutes": 10},
        blocking=True,
    )
    await hass.async_block_till_done()
    first_end = datetime.fromisoformat(_test_windows(hass)[0]["end"])

    await hass.services.async_call(
        DOMAIN,
        "test_charge",
        {"kwh": 5.0, "duration_minutes": 30},
        blocking=True,
    )
    await hass.async_block_till_done()
    windows = _test_windows(hass)
    assert len(windows) == 1
    assert windows[0]["kwh"] == 5.0
    start = datetime.fromisoformat(windows[0]["start"])
    end = datetime.fromisoformat(windows[0]["end"])
    assert end - start == timedelta(minutes=30)

    # The cancelled timer must not drop the replacement window.
    async_fire_time_changed(hass, first_end + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert len(_test_windows(hass)) == 1


async def test_test_charge_service_validation(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Non-positive or non-numeric parameters are rejected."""
    await _setup(hass, entry_data)
    with pytest.raises(ValueError):
        await hass.services.async_call(
            DOMAIN, "test_charge", {"kwh": 0}, blocking=True
        )
    with pytest.raises(ValueError):
        await hass.services.async_call(
            DOMAIN, "test_charge", {"duration_minutes": -5}, blocking=True
        )
    with pytest.raises(ValueError):
        await hass.services.async_call(
            DOMAIN, "test_charge", {"kwh": "abc"}, blocking=True
        )
    assert _test_windows(hass) == []


async def test_test_charge_service_targeting(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Targeting a different entity does nothing; the plan sensor works."""
    await _setup(hass, entry_data)
    await hass.services.async_call(
        DOMAIN, "test_charge", {"entity_id": "sensor.other"}, blocking=True
    )
    await hass.async_block_till_done()
    assert _test_windows(hass) == []

    await hass.services.async_call(
        DOMAIN, "test_charge", {"entity_id": PLAN_SENSOR}, blocking=True
    )
    await hass.async_block_till_done()
    assert len(_test_windows(hass)) == 1


async def test_test_charge_without_forecast_synthesizes_plan(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """With no forecast data the overlay still publishes a readable plan."""
    await _setup(hass, entry_data)
    entry_id = next(iter(hass.data[DOMAIN]))
    forecast = hass.data[DOMAIN][entry_id]
    plan_sensor = hass.data[DOMAIN][f"{entry_id}_plan"]

    # Simulate a forecast sensor that has no data yet.
    forecast._attr_native_value = 0.0
    forecast._attr_extra_state_attributes = {
        "forecast_start": None,
        "elapsed_hours": 0,
        "forecast_avg": [],
        "forecast_max": [],
        "day_totals": {},
        "day_max": {},
    }
    forecast.async_write_ha_state()
    await hass.async_block_till_done()
    plan_sensor._recalc()
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    assert hass.states.get(PLAN_SENSOR).attributes["charge_plan"] == []

    await hass.services.async_call(
        DOMAIN, "test_charge", {"kwh": 2.0}, blocking=True
    )
    await hass.async_block_till_done()
    state = hass.states.get(PLAN_SENSOR)
    assert state.attributes["forecast_start"] is not None
    assert state.attributes["charge_plan"]
    assert max(state.attributes["charge_plan"]) >= 2.0
    assert len(_test_windows(hass)) == 1
    assert state.state != "none"
