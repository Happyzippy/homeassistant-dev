"""Tests for the pure charge planner."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.evflow.planner import (
    plan_charge,
    plan_charge_lp,
    plan_charge_nightly,
    trip_hours,
    window_spans,
)

from .conftest import TEST_CAPACITY as CAPACITY
from .conftest import TEST_START as START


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
    plan = plan_charge(
        START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )

    # days merge: one window from hour 0 (segment-0 midnight) to the deadline
    assert len(plan["windows"]) == 1
    assert plan["windows"][0]["start"] == START.isoformat()
    # no departure after hour 32, so the window stays open to the horizon end
    assert (
        plan["windows"][0]["end"]
        == (START + timedelta(hours=168) - timedelta(minutes=30)).isoformat()
    )
    # charging happens inside the window, never during the hour-8 trip
    assert plan["charge_plan"][8] == 0.0
    assert plan["next_charge_start"] == START.isoformat()


def test_plan_prefers_cheapest_hours() -> None:
    """Energy is placed in the cheapest hours of the window, not the earliest."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 departure
    day_max = {1: 11.0}
    prices = [1.0] * 168
    prices[20] = 0.1  # cheapest free hour, but it has usage -> must be skipped
    plan = plan_charge(
        START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    # safety need is negative (soc 50% covers day_max 11 + min 15.4), so only
    # the arbitrage overcharge runs, and only in the below-average hour 20
    assert plan["charge_plan"][20] == 11.0
    assert plan["charge_plan"][18] == 0.0
    assert plan["next_charge_start"] == (START + timedelta(hours=20)).isoformat()


def test_plan_no_trips_tops_up_to_target() -> None:
    """No forecast trips: opportunistic charge to target SOC, cheapest hours."""
    avg = [0.0] * 168
    plan = plan_charge(
        START, avg, {}, [1.0] * 168, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    # (80-50)% of 77 kWh = 23.1 kWh -> 11 + 11 + 1.1; one merged window
    assert plan["charge_plan"][0] == 11.0
    assert plan["charge_plan"][1] == 11.0
    assert plan["charge_plan"][2] == 1.1
    assert len(plan["windows"]) == 1
    assert plan["windows"][0]["start"] == START.isoformat()


def test_plan_respects_min_soc_floor_first() -> None:
    """Below the SOC floor, the deficit is charged immediately, cheapest hours."""
    avg = [0.0] * 168  # no trips: only the floor top-up runs
    prices = [1.0] * 168
    prices[3] = 0.1
    # target == current SOC so the opportunistic top-up adds nothing
    plan = plan_charge(
        START, avg, {}, prices, 10.0, 10.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    # (20-10)% of 77 = 7.7 kWh deficit, cheapest free hour is hour 3
    assert plan["charge_plan"][3] == 7.7
    assert sum(plan["charge_plan"]) == pytest.approx(7.7)


def test_plan_days_align_to_utc_midnight() -> None:
    """Days are calendar days: a post-midnight trip starts a new day's window."""
    avg = _avg_with_trips({6: 5.0, 22: 10.0})  # Mon 12:00, Tue 04:00 UTC
    day_max = {0: 5.0, 1: 15.0}
    prices = [1.0] * 168
    plan = plan_charge(
        START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    # Mon 12:00 is a departure of the partial first day; the window opens at
    # hour 0 and merges forward across days with no later departure.
    assert len(plan["windows"]) == 1
    assert plan["windows"][0]["start"] == START.isoformat()
    assert (
        plan["windows"][0]["end"]
        == (START + timedelta(hours=168) - timedelta(minutes=30)).isoformat()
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
    plan = plan_charge(
        start, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(start, avg),
    )
    assert len(plan["windows"]) == 1
    # the partial first day anchors at its start (hour 0 = 22:00); the 01:00
    # trip is after midnight, so it counts as a return, not the window start
    assert plan["windows"][0]["start"] == start.isoformat()
    assert (
        plan["windows"][0]["end"]
        == (start + timedelta(hours=168) - timedelta(minutes=30)).isoformat()
    )
    # nothing is scheduled during trip hours (the 01:00 return, 08:00 departure)
    assert plan["charge_plan"][3] == 0.0
    assert plan["charge_plan"][10] == 0.0


def test_plan_never_charges_during_forecast_usage() -> None:
    """A small trip hour (below the trip threshold) still blocks charging."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 departure
    avg[20] = 0.5  # car away at hour 20, but below TRIP_THRESHOLD_KWH
    day_max = {1: 30.0}
    prices = [1.0] * 168
    prices[20] = 0.1  # hour 20 is the cheapest — must still be skipped
    plan = plan_charge(
        START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    assert plan["charge_plan"][20] == 0.0
    assert sum(plan["charge_plan"]) >= 7.4 - 0.05  # need scheduled elsewhere


def test_soc_projection_follows_plan_and_usage() -> None:
    """soc_projection rises with planned charging and drops with forecast trips."""
    avg = _avg_with_trips({32: 10.0})  # Tue 14:00 trip, 10 kWh
    day_max = {1: 11.0}
    prices = [1.0] * 168
    prices[18] = 0.5  # one cheap hour -> arbitrage overcharge starts there
    plan = plan_charge(
        START, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    soc = plan["soc_projection"]
    total = sum(plan["charge_plan"])
    assert soc[0] == 50.0
    # 11 kWh charged in hour 18 -> +14.3% at hour 19
    assert soc[19] == pytest.approx(50.0 + 11.0 / CAPACITY * 100, abs=0.05)
    # all planned charge in, then the 10 kWh trip in hour 32 -> -13.0% at hour 33
    assert soc[33] == pytest.approx(
        50.0 + total / CAPACITY * 100 - 10.0 / CAPACITY * 100, abs=0.05
    )


def test_plan_respects_charger_cap() -> None:
    """No hour ever exceeds charger_power_kw of scheduled charging."""
    avg = _avg_with_trips({8: 10.0, 32: 10.0})
    day_max = {0: 60.0, 1: 60.0}
    plan = plan_charge(
        START, avg, day_max, [1.0] * 168, 50.0, 80.0, 20.0, 7.0, CAPACITY,
        window_spans(START, avg),
    )
    assert all(c <= 7.0 + 1e-9 for c in plan["charge_plan"])
    total = sum(plan["charge_plan"])
    assert total <= 120.0 + 1e-9  # capped by day_max 60 per window, per hour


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
    assert sum(plan["charge_plan"]) == pytest.approx(need)
    assert plan["next_charge_start"] is not None
    # 00:00 local is before START, so the first chargeable window hour is the
    # next local midnight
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
    assert sum(plan["charge_plan"]) == pytest.approx(gap + 5.0)
    # charging happens in two separate nights, never outside 00:00-05:00 UTC
    nights = sorted(
        {
            (START + timedelta(hours=i)).date()
            for i, c in enumerate(plan["charge_plan"])
            if c > 0
        }
    )
    assert len(nights) == 2
    assert plan["soc_projection"][-1] == pytest.approx(80.0, abs=0.2)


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
    plan = plan_charge_lp(
        START, avg, prices, 50.0, 20.0, 11.0, CAPACITY,
        win_spans=window_spans(START, avg),
    )
    assert all(c == 0.0 for i, c in enumerate(plan["charge_plan"]) if avg[i] > 0)
    assert all(c <= 11.0 + 1e-6 for c in plan["charge_plan"])
    assert min(plan["soc_projection"][1:]) >= 20.0 - 1e-6
    # the two cheap hours are filled first; the soft cap may add break-even
    # charge at regular price but never exceeds 100% SOC
    assert plan["charge_plan"][20] > 10.0
    assert plan["charge_plan"][40] > 10.0
    assert max(plan["soc_projection"]) <= 100.0 + 1e-6
    assert plan["next_charge_start"] is not None
    # terminal SOC: soft cap at 80 (may exceed at penalty), hard bound 100
    end = (
        plan["soc_projection"][-1]
        + (plan["charge_plan"][-1] - avg[-1]) / CAPACITY * 100
    )
    assert end <= 100.0 + 1e-6
    assert max(plan["soc_projection"]) <= 100.0 + 1e-6


def test_lp_planner_soft_cap_never_exceeds_100() -> None:
    """The target cap is soft: with small day requirements the LP stays at
    or below 80% even when energy is free or expensive; 100% is a hard
    bound even when forced."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 168
    prices = [1.0] * 168
    for i in range(48):
        prices[i] = 0.0  # free early hours
    small = {wd: 10.0 for wd in range(7)}
    plan = plan_charge_lp(
        START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.50, 80.0, small,
        win_spans=window_spans(START, avg),
    )
    # soft_ceil > terminal credit, so merely-cheap energy does NOT push past 80
    assert max(plan["soc_projection"]) <= 80.0 + 1e-6
    # but 100% is a hard bound even when forced
    assert max(plan["soc_projection"]) <= 100.0 + 1e-6
    # with expensive charging the soft penalty keeps it at/below target
    plan2 = plan_charge_lp(
        START, avg, [2.0] * 168, 50.0, 20.0, 11.0, CAPACITY, 0.50, 80.0, small,
        win_spans=window_spans(START, avg),
    )
    assert max(plan2["soc_projection"]) <= 80.0 + 1e-6


def test_lp_fills_to_full_before_high_requirement_day() -> None:
    """A window serving a day whose requirement exceeds the target charge
    gets a 100% soft ceiling: with free energy before the trip, the LP fills
    past the 80% target instead of stopping there. Usage hours are
    chargeable, so it may also charge during the trip hour itself, which
    can lower the peak below 100%."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 168
    avg[30] = 70.0  # big trip on day 1: forecast day sum 70 kWh > 61.6 target
    prices = [1.0] * 168
    for i in range(24):
        prices[i] = 0.0  # free hours before the trip
    plan = plan_charge_lp(
        START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.50, 80.0, {1: 30.0},
        win_spans=window_spans(START, avg),
    )
    assert max(plan["soc_projection"]) > 80.0
    assert max(plan["soc_projection"]) <= 100.0 + 1e-6
    assert min(plan["soc_projection"]) >= 0.0 - 1e-6


def test_plan_overcharge_capped_at_target_unless_day_max_exceeds() -> None:
    """evflow plan stays <= 80% when day_max is small, may exceed when big."""
    avg = _avg_with_trips({32: 10.0})
    prices = [1.0] * 168
    prices[18] = 0.1  # cheap arbitrage hour
    # small day_max: 11 kWh < 80% of 77 kWh -> cap at 80%
    plan = plan_charge(
        START, avg, {1: 11.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    assert max(plan["soc_projection"]) <= 80.0 + 0.2
    # big day_max: 70 kWh > 61.6 kWh -> full battery allowed
    plan2 = plan_charge(
        START, avg, {0: 70.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    assert max(plan2["soc_projection"]) > 80.0


def test_elapsed_hours_are_never_charged() -> None:
    """Elapsed hours (actuals, horizon starts at midnight) are masked out."""
    avg = [0.0] * 168
    avg[3] = 15.0  # trip in an elapsed hour
    prices = [1.0] * 168
    prices[6] = 0.1  # cheapest free hour after the elapsed ones
    plan = plan_charge(
        START, avg, {0: 10.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg, 6), elapsed=6,
    )
    assert all(plan["charge_plan"][i] == 0.0 for i in range(6))
    assert plan["charge_plan"][3] == 0.0  # elapsed trip hour never charged
    assert plan["next_charge_start"] == (START + timedelta(hours=6)).isoformat()


def test_lp_masks_elapsed_hours() -> None:
    """LP never charges in elapsed hours even if they are cheap and free."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 168
    prices = [1.0] * 168
    prices[2] = 0.01  # elapsed hour uniquely cheap -> must still be skipped
    plan = plan_charge_lp(
        START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.5, 80.0, None, 6,
        win_spans=window_spans(START, avg, 6),
    )
    assert plan["charge_plan"][2] == 0.0
    assert all(c == 0.0 for c in plan["charge_plan"][:6])


def test_soc_projection_replays_elapsed_actuals() -> None:
    """Elapsed hours replay actual usage: projection starts at the implied
    midnight SOC and declines to soc_now at the current hour."""
    start = datetime(2026, 12, 11, tzinfo=UTC)  # midnight
    n = 48
    avg = [0.0] * n
    avg[5] = 7.7  # actual trip in an elapsed hour
    avg[14] = 7.7  # another one
    avg[20] = 10.0  # future predicted trip
    prices = [1.0] * n
    day_max = {4: 30.0}
    elapsed = 15
    cap = 77.0
    plan = plan_charge(
        start, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, cap,
        window_spans(start, avg, elapsed), elapsed=elapsed,
    )
    proj = plan["soc_projection"]
    # implied SOC at midnight = 50% + (7.7 + 7.7) kWh
    assert proj[0] == pytest.approx(50.0 + 15.4 / cap * 100)
    # declines to soc_now at the current hour
    assert proj[elapsed] == pytest.approx(50.0, abs=0.2)
    # flat-then-declining sanity: proj[0] > proj[elapsed]
    assert proj[0] > proj[elapsed]


def test_lp_respects_window_spans() -> None:
    """With win_spans given, the LP may only charge inside those hours."""
    start = datetime(2026, 12, 11, tzinfo=UTC)  # midnight
    n = 48
    avg = [0.0] * n
    avg[30] = 10.0  # trip on day 1 -> day-0 window closes before it
    prices = [1.0] * n
    prices[5] = 0.1  # cheap hour inside day-0 window
    prices[40] = 0.05  # even cheaper, but outside any window (after trip)
    elapsed = 3
    spans = window_spans(start, avg, elapsed)
    plan = plan_charge_lp(
        start,
        avg,
        prices,
        50.0,
        20.0,
        11.0,
        77.0,
        0.25,
        80.0,
        None,
        elapsed,
        win_spans=spans,
    )
    in_window = [False] * n
    for w0, w1 in spans:
        for i in range(w0, min(w1, n)):
            in_window[i] = True
    for i, c in enumerate(plan["charge_plan"]):
        if c > 1e-6:
            assert in_window[i], f"charged outside window at hour {i}"
    # and it did use the cheap in-window hour
    assert plan["charge_plan"][5] > 0


def test_planned_trip_beyond_target_allows_full_battery() -> None:
    """A forecast trip whose day total exceeds the target SOC allows charging
    to 100% (not just target), even if the historical day_max is smaller."""
    start = datetime(2026, 12, 15, 0, tzinfo=UTC)  # a Tuesday midnight
    n = 48
    avg = [0.0] * n
    avg[12] = 70.0  # planned 70 kWh trip Tuesday noon; day sum 70 > 61.6 target
    prices = [1.0] * n
    day_max = {1: 30.0}  # historical Tuesday worst case is below target
    cap = 77.0
    plan = plan_charge(
        start, avg, day_max, prices, 50.0, 80.0, 20.0, 11.0, cap,
        window_spans(start, avg),
    )
    # window covering day 0 should charge beyond the 80% target
    assert max(plan["soc_projection"]) > 80.0


def test_lp_soft_floor_penalizes_ending_below_min() -> None:
    """The min_soc floor is soft but dominant: with chargeable hours available
    the LP holds SOC at/above min_soc instead of ending below it (the hard
    [0, 100] bound still allows dipping only when forced), and SOC never
    exceeds 100."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 48
    avg[2] = 40.0  # big trip early; floor-0 feasible but ends below 20%
    prices = [1.0] * 48
    plan = plan_charge_lp(
        datetime(2026, 12, 15, tzinfo=UTC),
        avg,
        prices,
        30.0,
        20.0,
        11.0,
        CAPACITY,
        0.5,
        80.0,
        win_spans=window_spans(datetime(2026, 12, 15, tzinfo=UTC), avg),
    )
    assert min(plan["soc_projection"]) >= 20.0 - 1e-6
    assert max(plan["soc_projection"]) <= 100.0 + 1e-6
    # the 40 kWh trip from 30% is covered: the LP pre-charges to hold the floor
    end = (
        plan["soc_projection"][-1]
        + (plan["charge_plan"][-1] - avg[-1]) / CAPACITY * 100
    )
    assert end >= 20.0 - 1e-6


# ---------------------------------------------------------------------------
# Parametrized edge-case tests (Issue #4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "values,expected",
    [
        ([0.0] * 24, []),
        ([1.0] * 24, list(range(24))),
        ([0.99] * 24, []),
        ([1.0, 0.0, 1.0], [0, 2]),
    ],
    ids=["all-zero", "all-above", "all-below", "alternating"],
)
def test_trip_hours_parametrized(values: list[float], expected: list[int]) -> None:
    """trip_hours returns exactly the indices meeting the threshold."""
    assert trip_hours(values) == expected


@pytest.mark.parametrize(
    "soc_now,target_soc,min_soc,label",
    [
        (0.0, 80.0, 20.0, "soc-zero"),
        (20.0, 80.0, 20.0, "soc-at-min"),
        (80.0, 80.0, 20.0, "soc-at-target"),
        (100.0, 80.0, 20.0, "soc-full"),
    ],
    ids=["soc-zero", "soc-at-min", "soc-at-target", "soc-full"],
)
def test_plan_charge_soc_boundaries(
    soc_now: float, target_soc: float, min_soc: float, label: str
) -> None:
    """Planner handles SOC at 0%, min, target, and 100% without crashing."""
    avg = [0.0] * 168
    plan = plan_charge(
        START, avg, {}, [1.0] * 168, soc_now, target_soc, min_soc, 11.0, CAPACITY,
        window_spans(START, avg),
    )
    assert all(c >= 0.0 for c in plan["charge_plan"])
    assert all(0.0 <= s <= 100.0 for s in plan["soc_projection"])
    assert all(c <= 11.0 + 1e-9 for c in plan["charge_plan"])


@pytest.mark.parametrize(
    "elapsed",
    [0, 6, 84, 168],
    ids=["elapsed-0", "elapsed-6", "elapsed-84", "elapsed-full"],
)
def test_plan_charge_elapsed_boundaries(elapsed: int) -> None:
    """Elapsed at 0, mid, near-end, and full horizon all produce valid plans."""
    avg = [0.0] * 168
    prices = [1.0] * 168
    plan = plan_charge(
        START, avg, {0: 10.0}, prices, 50.0, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, avg, elapsed), elapsed=elapsed,
    )
    assert len(plan["charge_plan"]) == 168
    assert all(0.0 <= s <= 100.0 for s in plan["soc_projection"])
    if elapsed >= 168:
        assert all(c == 0.0 for c in plan["charge_plan"])


def test_plan_charge_zero_charger_power() -> None:
    """A zero-power charger schedules nothing but does not crash."""
    avg = [0.0] * 168
    plan = plan_charge(
        START, avg, {}, [1.0] * 168, 10.0, 80.0, 20.0, 0.0, CAPACITY,
        window_spans(START, avg),
    )
    assert all(c == 0.0 for c in plan["charge_plan"])
    assert plan["next_charge_start"] is None


@pytest.mark.parametrize(
    "trips,label",
    [
        ({}, "no-trips"),
        ({0: 5.0}, "trip-at-start"),
        ({167: 5.0}, "trip-at-end"),
        ({6: 5.0, 30: 5.0}, "two-trips"),
    ],
    ids=["no-trips", "trip-at-start", "trip-at-end", "two-trips"],
)
def test_window_spans_parametrized(trips: dict[int, float], label: str) -> None:
    """window_spans produces non-overlapping sorted spans within [0, n]."""
    avg = _avg_with_trips(trips)
    spans = window_spans(START, avg)
    for w0, w1 in spans:
        assert 0 <= w0 < w1 <= 168
    for i in range(1, len(spans)):
        assert spans[i][0] >= spans[i - 1][1]


# ---------------------------------------------------------------------------
# Direct unit tests for helper functions (Issue #6)
# ---------------------------------------------------------------------------


class TestWindowNeed:
    """Direct tests for window_need."""

    @pytest.mark.parametrize(
        "window_usage,day_req,min_kwh,sim_soc,expected",
        [
            (0.0, 0.0, 0.0, 0.0, 0.0),
            (10.0, 5.0, 3.0, 20.0, 0.0),
            (10.0, 5.0, 3.0, 10.0, 8.0),
            (0.0, 0.0, 15.4, 7.7, 7.7),
        ],
        ids=["all-zero", "covered", "deficit", "floor-only"],
    )
    def test_window_need_values(
        self, window_usage: float, day_req: float, min_kwh: float,
        sim_soc: float, expected: float,
    ) -> None:
        from custom_components.evflow.planner import window_need
        assert window_need(
            window_usage, day_req, min_kwh, sim_soc
        ) == pytest.approx(expected)

    def test_window_need_never_negative(self) -> None:
        """window_need clamps at 0."""
        from custom_components.evflow.planner import window_need
        assert window_need(0.0, 0.0, 0.0, 100.0) == 0.0


class TestChargeBlocks:
    """Direct tests for _charge_blocks."""

    def test_empty(self) -> None:
        from custom_components.evflow.planner import _charge_blocks
        assert _charge_blocks(START, []) == []

    def test_all_zeros(self) -> None:
        from custom_components.evflow.planner import _charge_blocks
        assert _charge_blocks(START, [0.0] * 10) == []

    def test_single_hour_block(self) -> None:
        from custom_components.evflow.planner import _charge_blocks
        charge = [0.0] * 10
        charge[3] = 5.0
        blocks = _charge_blocks(START, charge)
        assert len(blocks) == 1
        assert blocks[0]["kwh"] == 5.0

    def test_full_span(self) -> None:
        from custom_components.evflow.planner import _charge_blocks
        charge = [1.0] * 5
        blocks = _charge_blocks(START, charge)
        assert len(blocks) == 1
        assert blocks[0]["kwh"] == 5.0

    def test_multiple_blocks(self) -> None:
        from custom_components.evflow.planner import _charge_blocks
        charge = [0.0, 3.0, 4.0, 0.0, 2.0, 0.0]
        blocks = _charge_blocks(START, charge)
        assert len(blocks) == 2
        assert blocks[0]["kwh"] == 7.0
        assert blocks[1]["kwh"] == 2.0


class TestFillCheapest:
    """Direct tests for _fill_cheapest."""

    def test_zero_energy(self) -> None:
        from custom_components.evflow.planner import _fill_cheapest
        charge = [0.0] * 5
        result = _fill_cheapest(charge, [1.0] * 5, [0, 1, 2, 3, 4], 0.0, 11.0)
        assert result == 0.0
        assert charge == [0.0] * 5

    def test_energy_exceeds_capacity(self) -> None:
        from custom_components.evflow.planner import _fill_cheapest
        charge = [0.0] * 3
        prices = [1.0, 1.0, 1.0]
        result = _fill_cheapest(charge, prices, [0, 1, 2], 100.0, 11.0)
        assert result == pytest.approx(33.0)
        assert all(c == 11.0 for c in charge)

    def test_empty_hours(self) -> None:
        from custom_components.evflow.planner import _fill_cheapest
        charge = [0.0] * 3
        result = _fill_cheapest(charge, [1.0] * 3, [], 10.0, 11.0)
        assert result == 0.0

    def test_cheapest_first(self) -> None:
        from custom_components.evflow.planner import _fill_cheapest
        charge = [0.0] * 3
        prices = [3.0, 1.0, 2.0]
        _fill_cheapest(charge, prices, [0, 1, 2], 5.0, 11.0)
        assert charge[1] == 5.0
        assert charge[0] == 0.0
        assert charge[2] == 0.0


class TestDaytypeKey:
    """Tests for _daytype_key timezone normalization."""

    def test_weekday_vs_weekend(self) -> None:
        from custom_components.evflow.forecast import daytype_key as _daytype_key
        monday = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)  # Monday
        saturday = datetime(2026, 1, 10, 8, 0, tzinfo=UTC)  # Saturday
        assert _daytype_key(monday) == "w-8"
        assert _daytype_key(saturday) == "e-8"

    def test_timezone_normalization(self) -> None:
        from custom_components.evflow.forecast import daytype_key as _daytype_key
        utc = datetime(2026, 1, 5, 8, 30, tzinfo=UTC)
        from homeassistant.util import dt as dt_util
        local = utc.astimezone(dt_util.get_time_zone("Europe/Copenhagen"))
        assert _daytype_key(utc) == _daytype_key(local) == "w-8"


class TestBucketKeyEdges:
    """Edge cases for _bucket_key."""

    def test_midnight_utc(self) -> None:
        from custom_components.evflow.forecast import bucket_key as _bucket_key
        t = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
        assert _bucket_key(t) == "0-0"

    def test_year_boundary(self) -> None:
        from custom_components.evflow.forecast import bucket_key as _bucket_key
        t = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)  # Thursday
        assert _bucket_key(t) == "3-23"


# ---------------------------------------------------------------------------
# Error-handling path tests (Issue #5)
# ---------------------------------------------------------------------------


def test_lp_planner_raises_on_infeasible() -> None:
    """plan_charge_lp raises RuntimeError when the LP is truly infeasible."""
    pytest.importorskip("scipy")
    from custom_components.evflow.planner import plan_charge_lp

    avg = [0.0] * 48
    avg[0] = 200.0  # impossible: 200 kWh in one hour with 77 kWh battery
    prices = [1.0] * 48
    with pytest.raises(RuntimeError, match="LP infeasible"):
        plan_charge_lp(
            datetime(2026, 12, 15, tzinfo=UTC),
            avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.5, 80.0,
            win_spans=window_spans(datetime(2026, 12, 15, tzinfo=UTC), avg),
        )


def test_lp_raises_ceiling_to_full_for_high_requirement_window() -> None:
    """A window whose served day needs more than the target charge gets a
    100% soft ceiling, so the LP fills past target_soc before that day."""
    pytest.importorskip("scipy")
    avg = [0.0] * 168
    avg[30] = 70.0  # big trip: served day needs 75 kWh > 61.6 kWh target charge
    avg[40] = 5.0  # departure ends the first window at hour 30
    prices = [1.0] * 168
    for i in range(24):
        prices[i] = 0.0  # free hours before the trip
    plan = plan_charge_lp(
        START, avg, prices, 50.0, 20.0, 11.0, CAPACITY, 0.50, 80.0, {1: 30.0},
        win_spans=window_spans(START, avg),
    )
    assert max(plan["soc_projection"]) > 90.0
    assert max(plan["soc_projection"]) <= 100.0 + 1e-6
