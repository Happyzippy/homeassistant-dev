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
    """Two trip days: energy lands in the arrival→deadline windows."""
    avg = _avg_with_trips({8: 10.0, 32: 10.0})  # Mon 08:00, Tue 08:00
    day_max = {0: 20.0, 1: 25.0}
    prices = [1.0] * 168
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)

    # Day 0 window: hours 0..7, 20 kWh at 11 kW/h -> 11 + 9 in hours 0,1
    assert plan["charge_plan"][0] == 11.0
    assert plan["charge_plan"][1] == 9.0
    assert all(plan["charge_plan"][i] == 0.0 for i in range(2, 8))
    # Day 1 window: hours 8..31, 25 kWh -> 11 + 11 + 3 in hours 8,9,10
    assert plan["charge_plan"][8] == 11.0
    assert plan["charge_plan"][9] == 11.0
    assert plan["charge_plan"][10] == 3.0
    assert len(plan["windows"]) == 2
    # Deadline for day 0 = first trip hour (08:00) minus 30 min
    deadline = START + timedelta(hours=8) - timedelta(minutes=30)
    assert plan["windows"][0]["end"] == deadline.isoformat()
    assert plan["next_charge_start"] == START.isoformat()


def test_plan_prefers_cheapest_hours() -> None:
    """Energy is placed in the cheapest hours of the window, not the earliest."""
    avg = _avg_with_trips({8: 10.0})
    day_max = {0: 11.0}
    prices = [1.0] * 168
    prices[5] = 0.1  # cheapest hour in the day-0 window
    plan = plan_charge(START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY)
    assert plan["charge_plan"][5] == 11.0
    assert plan["charge_plan"][0] == 0.0
    assert plan["next_charge_start"] == (START + timedelta(hours=5)).isoformat()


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
    avg = _avg_with_trips({8: 10.0})
    day_max = {}  # no energy sizing, isolates the floor top-up
    prices = [1.0] * 168
    prices[3] = 0.1
    plan = plan_charge(START, avg, day_max, prices, 10.0, 80.0, 20.0, 11.0, CAPACITY)
    # (20-10)% of 77 = 7.7 kWh deficit, cheapest hour from now is hour 3
    assert plan["charge_plan"][3] == 7.7
    assert sum(plan["charge_plan"]) == 7.7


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
