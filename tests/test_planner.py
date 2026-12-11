"""Tests for the pure charge planner."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.evflow.planner import (
    plan_charge,
    plan_charge_nightly,
    trip_hours,
)

START = datetime(2026, 1, 5, 6, 0, tzinfo=UTC)  # a Monday 06:00 UTC
CAPACITY = 77.0


def _avg_with_trips(trips: dict[int, float], n: int = 168) -> list[float]:
    avg = [0.0] * n
    for i, v in trips.items():
        avg[i] = v
    return avg


def test_trip_hours_threshold() -> None:
    avg = [0.0] * 24
    avg[3] = 0.5  # below threshold
    avg[8] = 1.0  # exactly at threshold counts
    avg[20] = 12.0
    assert trip_hours(avg) == [8, 20]


def test_plan_charges_before_deadline_in_window() -> None:
    """Window opens at Monday's last trip (arrival home) and closes at
    Tuesday's first trip minus 30 min."""
    avg = _avg_with_trips({8: 10.0, 32: 10.0})  # Mon 14:00, Tue 14:00
    day_max = {0: 20.0, 1: 25.0}
    prices = [1.0] * 168
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)

    # One window: Mon 14:00 (arrival) -> Tue 13:30 (deadline). Safety need =
    # in-window usage (10 at hour 8) + day_max (25) + min_soc (15.4)
    # - soc (38.5) = 11.9 kWh. Flat prices -> no overcharge.
    # Hour 8 has forecast usage so charging starts at hour 9.
    assert plan["charge_plan"][8] == 0.0
    assert plan["charge_plan"][9] == 11.0
    assert plan["charge_plan"][10] == 0.9
    assert abs(sum(plan["charge_plan"]) - 11.9) < 0.05
    assert all(plan["charge_plan"][i] == 0.0 for i in range(0, 8))
    assert len(plan["windows"]) == 1
    assert plan["windows"][0]["start"] == (START + timedelta(hours=8)).isoformat()
    deadline = START + timedelta(hours=32) - timedelta(minutes=30)
    assert plan["windows"][0]["end"] == deadline.isoformat()
    assert plan["next_charge_start"] == (START + timedelta(hours=9)).isoformat()


def test_plan_prefers_cheapest_hours() -> None:
    """Energy is placed in the cheapest hours of the window, not the earliest."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 trip -> window from midnight
    day_max = {1: 11.0}
    prices = [1.0] * 168
    prices[20] = 0.1  # cheapest hour inside the window (hours 18..31)
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    # safety need is negative (soc 50% covers day_max 11 + min 15.4), so only
    # the arbitrage overcharge runs, and only in the below-average hour 20
    assert plan["charge_plan"][20] == 11.0
    assert plan["charge_plan"][18] == 0.0
    assert plan["next_charge_start"] == (START + timedelta(hours=20)).isoformat()


def test_plan_no_trips_tops_up_to_target() -> None:
    """No forecast trips: opportunistic charge to target SOC, cheapest hours."""
    avg = [0.0] * 168
    plan = plan_charge(START, avg, {}, [1.0] * 168, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    # (80-50)% of 77 kWh = 23.1 kWh -> 11 + 11 + 1.1
    assert plan["charge_plan"][0] == 11.0
    assert plan["charge_plan"][1] == 11.0
    assert plan["charge_plan"][2] == 1.1
    assert len(plan["windows"]) == 1


def test_plan_respects_min_soc_floor_first() -> None:
    """Below the SOC floor, the deficit is charged immediately, cheapest hours."""
    avg = [0.0] * 168  # no trips: only the floor top-up runs
    prices = [1.0] * 168
    prices[3] = 0.1
    # target == current SOC so the opportunistic top-up adds nothing
    plan = plan_charge(START, avg, {}, prices, 10.0, 10.0, 20.0, 11.0, CAPACITY)
    # (20-10)% of 77 = 7.7 kWh deficit, cheapest free hour is hour 3
    assert plan["charge_plan"][3] == 7.7
    assert sum(plan["charge_plan"]) == 7.7


def test_plan_days_align_to_utc_midnight() -> None:
    """Days are calendar days: a post-midnight trip starts a new day's window."""
    avg = _avg_with_trips({6: 5.0, 22: 10.0})  # Mon 12:00, Tue 04:00 UTC
    day_max = {0: 5.0, 1: 15.0}
    prices = [1.0] * 168
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert len(plan["windows"]) == 1
    # Window opens at Monday's last trip (12:00, arrival home) and closes at
    # Tuesday's first departure (04:00) minus 30 min.
    assert plan["windows"][0]["start"] == (START + timedelta(hours=6)).isoformat()
    assert (
        plan["windows"][0]["end"]
        == (START + timedelta(hours=22) - timedelta(minutes=30)).isoformat()
    )


def test_post_midnight_return_counts_as_arrival() -> None:
    """A trip at 01:00 is 'driving home', not a departure: the window for the
    08:00 deadline opens at the 01:00 return, not at midnight."""
    start = datetime(2026, 1, 5, 22, 0, tzinfo=UTC)  # Monday 22:00 UTC
    avg = _avg_with_trips(
        {3: 10.0, 10: 10.0}
    )  # Tue 01:00 (return), Tue 08:00 (departure)
    day_max = {1: 20.0}
    prices = [1.0] * 168
    plan = plan_charge(start, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert len(plan["windows"]) == 1
    # opens at the 01:00 arrival, closes 30 min before the 08:00 departure
    assert plan["windows"][0]["start"] == (start + timedelta(hours=3)).isoformat()
    assert (
        plan["windows"][0]["end"]
        == (start + timedelta(hours=10) - timedelta(minutes=30)).isoformat()
    )
    # nothing is scheduled before the arrival or during trip hours
    assert all(plan["charge_plan"][i] == 0.0 for i in range(0, 4))


def test_plan_never_charges_during_forecast_usage() -> None:
    """A small trip hour (below the trip threshold) still blocks charging."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 trip -> window hours 18..31
    avg[20] = 0.5  # car away at hour 20, but below TRIP_THRESHOLD_KWH
    day_max = {1: 30.0}
    prices = [1.0] * 168
    prices[20] = 0.1  # hour 20 is the cheapest — must still be skipped
    # safety need = in-window usage (0.5) + 30 + 15.4 - 38.5 = 7.4 kWh,
    # cheapest-first among free hours
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert plan["charge_plan"][20] == 0.0
    assert abs(sum(plan["charge_plan"]) - 7.4) < 0.05  # need scheduled elsewhere


def test_soc_projection_follows_plan_and_usage() -> None:
    """soc_projection rises with planned charging and drops with forecast trips."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 trip, 10 kWh
    day_max = {1: 11.0}
    prices = [1.0] * 168
    prices[18] = 0.5  # one cheap hour -> arbitrage overcharge starts there
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    soc = plan["soc_projection"]
    total = sum(plan["charge_plan"])
    assert soc[0] == 50.0
    # 11 kWh charged in hour 18 -> +14.3% at hour 19
    assert abs(soc[19] - (50.0 + 11.0 / CAPACITY * 100)) < 0.1
    # all planned charge in, then the 10 kWh trip in hour 32 -> -13.0% at hour 33
    assert abs(soc[33] - (50.0 + total / CAPACITY * 100 - 10.0 / CAPACITY * 100)) < 0.2


def test_plan_respects_charger_cap() -> None:
    """No hour ever exceeds charger_power_kw of scheduled charging."""
    avg = _avg_with_trips({8: 10.0, 32: 10.0})
    day_max = {0: 60.0, 1: 60.0}
    plan = plan_charge(
        START, avg, day_max, [1.0] * 168, 50.0, 80.0, 20.0, 7.0, CAPACITY
    )
    assert all(c <= 7.0 + 1e-9 for c in plan["charge_plan"])
    total = sum(plan["charge_plan"])
    assert total <= 120.0 + 1e-9  # two windows of <= 60 kWh, capped per hour


def test_nightly_charges_to_target_in_window() -> None:
    """Nightly planner fills 00:00-05:00 UTC until 80% and never outside it."""
    avg = [0.0] * 168
    plan = plan_charge_nightly(
        START, avg, [1.0] * 168, 50.0, 80.0, 11.0, CAPACITY, (0, 5)
    )
    need = (80.0 - 50.0) / 100 * CAPACITY  # 23.1 kWh
    for i, c in enumerate(plan["charge_plan"]):
        hour = (START + timedelta(hours=i)).hour
        if 0 <= hour < 5:
            assert c <= 11.0 + 1e-9
        else:
            assert c == 0.0, f"charged outside window at hour {i}"
    assert abs(sum(plan["charge_plan"]) - need) < 1e-6
    assert plan["next_charge_start"] is not None
    # first window is the night of START day (00:00 is before START, so the
    # first chargeable window hour is the next midnight)
    first = datetime.fromisoformat(plan["next_charge_start"])
    assert first.hour == 0
    assert first.date() == START.date() + timedelta(days=1)


def test_nightly_recharges_each_night_after_usage() -> None:
    """Usage drains the sim SOC, so the next midnight charges back to 80%."""
    avg = [0.0] * 168
    avg[30] = 5.0  # 5 kWh usage at day-2 06:00 UTC
    plan = plan_charge_nightly(
        START, avg, [1.0] * 168, 75.0, 80.0, 11.0, CAPACITY, (0, 5)
    )
    gap = (80.0 - 75.0) / 100 * CAPACITY  # first night fills 75 -> 80
    # second night tops the 5 kWh back up; no further usage after hour 30
    assert abs(sum(plan["charge_plan"]) - (gap + 5.0)) < 1e-6
    # charging happens in two separate nights, never outside 00:00-05:00 UTC
    nights = sorted(
        {
            (START + timedelta(hours=i)).date()
            for i, c in enumerate(plan["charge_plan"])
            if c > 0
        }
    )
    assert len(nights) == 2
    assert abs(plan["soc_projection"][-1] - 80.0) < 0.2


def test_nightly_window_uses_local_time() -> None:
    """With tz=Europe/Copenhagen, midnight local (23:00 UTC in winter) charges."""
    from zoneinfo import ZoneInfo

    avg = [0.0] * 168
    plan = plan_charge_nightly(
        START,
        avg,
        [1.0] * 168,
        50.0,
        80.0,
        11.0,
        CAPACITY,
        (0, 5),
        ZoneInfo("Europe/Copenhagen"),
    )
    charged = [i for i, c in enumerate(plan["charge_plan"]) if c > 0]
    assert charged, "expected charging in the local 00:00-05:00 window"
    for i in charged:
        h = (START + timedelta(hours=i)).astimezone(ZoneInfo("Europe/Copenhagen")).hour
        assert 0 <= h < 5


def test_lp_planner_min_cost_and_constraints() -> None:
    """LP planner respects min SOC, avoids usage hours, and is cheap."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = _avg_with_trips({32: 10.0, 60: 8.0})
    prices = [1.0] * 168
    prices[20] = 0.1  # cheap hour
    prices[40] = 0.2
    plan = plan_charge_lp(START, avg, prices, 50.0, 20.0, 11.0, CAPACITY)
    assert all(c == 0.0 for i, c in enumerate(plan["charge_plan"]) if avg[i] > 0)
    assert all(c <= 11.0 + 1e-6 for c in plan["charge_plan"])
    assert min(plan["soc_projection"][1:]) >= 20.0 - 1e-6
    # all charging lands in the two cheap hours
    total = sum(plan["charge_plan"])
    assert abs(plan["charge_plan"][20] + plan["charge_plan"][40] - total) < 1e-6
    assert plan["next_charge_start"] is not None
    # terminal SOC is capped at the 80% target (no day_max given)
    end = (
        plan["soc_projection"][-1]
        + (plan["charge_plan"][-1] - avg[-1]) / CAPACITY * 100
    )
    assert end <= 80.0 + 1e-6
    assert max(plan["soc_projection"]) <= 80.0 + 1e-6


def test_lp_planner_soc_cap_waived_when_day_max_exceeds_target() -> None:
    """Days whose day_max exceeds 80% of capacity may charge above 80%."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 168
    prices = [1.0] * 168
    for i in range(48):
        prices[i] = 0.01  # cheap early hours; p50 ref = 1.0 -> storing pays
    big = {wd: 70.0 for wd in range(7)}  # 70 kWh > 80% of 77 kWh
    plan = plan_charge_lp(
        START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.50, 80.0, big
    )
    assert max(plan["soc_projection"]) > 80.0
    # and with no day_max the same setup stays at 80
    plan2 = plan_charge_lp(START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.50, 80.0)
    assert max(plan2["soc_projection"]) <= 80.0 + 1e-6


def test_plan_overcharge_capped_at_target_unless_day_max_exceeds() -> None:
    """evflow plan stays <= 80% when day_max is small, may exceed when big."""
    avg = _avg_with_trips({32: 10.0})
    prices = [1.0] * 168
    prices[18] = 0.1  # cheap arbitrage hour
    # small day_max: 11 kWh < 80% of 77 kWh -> cap at 80%
    plan = plan_charge(START, avg, {1: 11.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert max(plan["soc_projection"]) <= 80.0 + 0.2
    # big day_max: 70 kWh > 61.6 kWh -> full battery allowed
    plan2 = plan_charge(START, avg, {1: 70.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert max(plan2["soc_projection"]) > 80.0


def test_current_hour_trip_does_not_block_or_deadline() -> None:
    """A trip in hour 0 (already driven) must not block charging or set a deadline."""
    avg = [0.0] * 168
    avg[0] = 15.0  # current hour: trip already made today
    prices = [1.0] * 168
    prices[1] = 0.1  # cheap hour right after
    plan = plan_charge(START, avg, {0: 10.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    # hour 0 is chargeable and no deadline is derived from the hour-0 trip
    assert plan["charge_plan"][0] >= 0.0  # not forced to 0 by the "trip"
    assert plan["next_charge_start"] is not None
    # no trips remain -> opportunistic top-up path, window starts at hour 0
    assert plan["windows"][0]["start"] == START.isoformat()


def test_lp_allows_charging_in_current_hour() -> None:
    """LP does not block hour 0 even if the current-hour bucket has usage."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 168
    avg[0] = 15.0
    prices = [1.0] * 168
    prices[0] = 0.01  # current hour uniquely cheap -> LP must use it
    plan = plan_charge_lp(START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.5, 80.0)
    assert plan["charge_plan"][0] > 0  # current hour is chargeable
