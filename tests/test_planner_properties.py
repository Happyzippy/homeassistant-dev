"""Property-based tests for pure planner functions using Hypothesis."""

from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from custom_components.evflow.const import TRIP_THRESHOLD_KWH
from custom_components.evflow.planner import (
    plan_charge,
    plan_charge_nightly,
    trip_hours,
    window_need,
    window_spans,
)

from .conftest import TEST_CAPACITY as CAPACITY
from .conftest import TEST_START as START

N = 48  # shorter horizon keeps property tests fast


@settings(max_examples=50, deadline=5000)
@given(
    values=st.lists(
        st.floats(min_value=0.0, max_value=60.0), min_size=24, max_size=N
    )
)
def test_trip_hours_property(values: list[float]) -> None:
    """trip_hours returns sorted indices where value >= threshold."""
    result = trip_hours(values)
    assert result == sorted(result)
    for i in result:
        assert values[i] >= TRIP_THRESHOLD_KWH
    for i, v in enumerate(values):
        if v >= TRIP_THRESHOLD_KWH:
            assert i in result


@settings(max_examples=30, deadline=10000)
@given(
    forecast=st.lists(
        st.floats(min_value=0.0, max_value=30.0), min_size=N, max_size=N
    ),
    soc=st.floats(min_value=0.0, max_value=100.0),
)
def test_plan_charge_invariants(forecast: list[float], soc: float) -> None:
    """plan_charge always produces a valid plan within physical limits."""
    prices = [1.0] * N
    plan = plan_charge(
        START, forecast, {}, prices, soc, 80.0, 20.0, 11.0, CAPACITY,
        window_spans(START, forecast),
    )
    charge = plan["charge_plan"]
    assert len(charge) == N
    assert all(c >= 0.0 for c in charge)
    assert all(c <= 11.0 + 1e-6 for c in charge)
    for i, c in enumerate(charge):
        if forecast[i] > 0:
            assert c == 0.0, f"charged during usage hour {i}"
    projection = plan["soc_projection"]
    assert all(0.0 <= s <= 100.0 for s in projection)
    if all(c == 0.0 for c in charge):
        assert plan["next_charge_start"] is None
    else:
        assert plan["next_charge_start"] is not None


@settings(max_examples=30, deadline=10000)
@given(
    forecast=st.lists(
        st.floats(min_value=0.0, max_value=30.0), min_size=N, max_size=N
    ),
    soc=st.floats(min_value=0.0, max_value=100.0),
)
def test_nightly_charge_in_window(forecast: list[float], soc: float) -> None:
    """plan_charge_nightly only charges in 00:00-05:00 UTC hours."""
    plan = plan_charge_nightly(
        START, forecast, [1.0] * N, soc, 80.0, 11.0, CAPACITY, (0, 5),
    )
    for i, c in enumerate(plan["charge_plan"]):
        if c > 0:
            hour = (START + timedelta(hours=i)).hour
            assert 0 <= hour < 5, f"charged outside window at hour {i} (local {hour})"


@settings(max_examples=30, deadline=5000)
@given(
    forecast=st.lists(
        st.floats(min_value=0.0, max_value=30.0), min_size=N, max_size=N
    ),
)
def test_window_spans_invariants(forecast: list[float]) -> None:
    """window_spans are sorted, non-overlapping, and within bounds."""
    spans = window_spans(START, forecast)
    for w0, w1 in spans:
        assert 0 <= w0 < w1 <= N
    for i in range(1, len(spans)):
        assert spans[i][0] >= spans[i - 1][1]


@settings(max_examples=50, deadline=5000)
@given(
    window_usage=st.floats(min_value=0.0, max_value=100.0),
    day_req=st.floats(min_value=0.0, max_value=100.0),
    min_kwh=st.floats(min_value=0.0, max_value=100.0),
    sim_soc=st.floats(min_value=0.0, max_value=200.0),
)
def test_window_need_nonnegative(
    window_usage: float, day_req: float, min_kwh: float, sim_soc: float,
) -> None:
    """window_need is always >= 0."""
    assert window_need(window_usage, day_req, min_kwh, sim_soc) >= 0.0
