"""Tests for the pure charge planner."""

from datetime import UTC, datetime, timedelta

from custom_components.evflow.planner import plan_charge, trip_hours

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

    # One window: Mon 14:00 (arrival) -> Tue 13:30 (deadline). Hour 8 has
    # forecast usage so charging starts at hour 9: 11 + 11 + 3 = 25 kWh.
    assert plan["charge_plan"][8] == 0.0
    assert plan["charge_plan"][9] == 11.0
    assert plan["charge_plan"][10] == 11.0
    assert plan["charge_plan"][11] == 3.0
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
    day_max = {1: 11.0}
    prices = [1.0] * 168
    prices[20] = 0.1  # hour 20 is the cheapest — must still be skipped
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert plan["charge_plan"][20] == 0.0
    assert sum(plan["charge_plan"]) == 11.0  # full energy scheduled elsewhere


def test_soc_projection_follows_plan_and_usage() -> None:
    """soc_projection rises with planned charging and drops with forecast trips."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 trip, 10 kWh
    day_max = {1: 11.0}
    plan = plan_charge(
        START, avg, day_max, [1.0] * 168, 50.0, 80.0, 20.0, 11.0, CAPACITY
    )
    soc = plan["soc_projection"]
    assert soc[0] == 50.0
    # 11 kWh charged in hour 18 -> +14.3% at hour 19
    assert abs(soc[19] - (50.0 + 11.0 / CAPACITY * 100)) < 0.1
    # 10 kWh trip in hour 32 -> -13.0% at hour 33
    assert abs(soc[33] - (soc[19] - 10.0 / CAPACITY * 100)) < 0.1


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
