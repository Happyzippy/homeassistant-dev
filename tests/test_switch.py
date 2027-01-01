"""Tests for the EV Flow charger control switch."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.evflow.const import (
    CONF_BATTERY_SENSOR,
    CONF_CHARGER_LIMIT,
    CONF_CHARGER_SWITCH,
    CONF_PLUG_SENSOR,
    DOMAIN,
)

CAR_SWITCH = "switch.enyaq_charging"
CAR_LIMIT = "number.enyaq_charge_limit"
PLUG_SENSOR = "binary_sensor.enyaq_charging_cable"
BATTERY = "sensor.enyaq_battery_level"
CONTROL_ENTITY = "switch.mock_title_charger_control"

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)  # a Monday 12:00 UTC


@pytest.fixture
def car_entry_data(entry_data: dict) -> dict:
    """Config entry data including the car's charging entities."""
    return {
        **entry_data,
        CONF_CHARGER_SWITCH: CAR_SWITCH,
        CONF_CHARGER_LIMIT: CAR_LIMIT,
    }


@pytest.fixture
def plug_entry_data(car_entry_data: dict) -> dict:
    """Config entry data including the cable/plug sensor."""
    return {**car_entry_data, CONF_PLUG_SENSOR: PLUG_SENSOR}


@contextlib.contextmanager
def fake_clock(start: datetime):
    """Patch dt_util.utcnow (as used by the switch) to a mutable fake time."""
    current = [start]
    with patch(
        "custom_components.evflow.switch.dt_util.utcnow", new=lambda: current[0]
    ):
        yield current


async def _setup_car(
    hass: HomeAssistant, data: dict, options: dict | None = None
) -> tuple[MockConfigEntry, object]:
    """Set up EV Flow with car entities; return (entry, switch object)."""
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, hass.data[DOMAIN][f"{entry.entry_id}_switch"]


def _freeze_plan(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Stop the plan sensor from recalculating so tests control its attrs."""
    plan_sensor = hass.data[DOMAIN][f"{entry.entry_id}_plan"]
    plan_sensor._recalc = lambda: None


def _set_plan(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    kwh: float = 0.0,
    plan: list[float] | None = None,
    forecast_start: datetime | None = None,
    windows: list[dict] | None = None,
    next_start: str | None = None,
    now: datetime | None = None,
) -> None:
    """Patch the charge-plan sensor's published attributes and write state."""
    plan_sensor = hass.data[DOMAIN][f"{entry.entry_id}_plan"]
    now = now or dt_util.utcnow()
    start = forecast_start or (now - timedelta(hours=2)).replace(
        minute=0, second=0, microsecond=0
    )
    plan_sensor._attr_extra_state_attributes = {
        "forecast_start": start.isoformat(),
        "charge_plan": plan if plan is not None else [kwh] * 168,
        "soc_projection": [],
        "windows": windows or [],
        "next_charge_start": next_start,
        "target_soc": 80.0,
        "min_soc": 20.0,
        "charger_power_kw": 11.0,
        "planner": "heuristic",
    }
    plan_sensor._attr_native_value = next_start or "none"
    plan_sensor.async_write_ha_state()


def _mock_car_services(hass: HomeAssistant) -> list[tuple[str, dict]]:
    """Register mock car services; returns an ordered (service, data) log."""
    calls: list[tuple[str, dict]] = []

    def make(service: str):
        @callback
        def handler(call) -> None:
            calls.append((service, dict(call.data)))

        return handler

    hass.services.async_register("number", "set_value", make("number.set_value"))
    hass.services.async_register("switch", "turn_on", make("switch.turn_on"))
    hass.services.async_register("switch", "turn_off", make("switch.turn_off"))
    return calls


def _services_of(calls: list[tuple[str, dict]], service: str) -> list[dict]:
    """Data dicts of all recorded calls to one service."""
    return [data for name, data in calls if name == service]


# ---------------------------------------------------------------------------
# Entity setup
# ---------------------------------------------------------------------------


async def test_switch_created_default_off(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """The control switch exists, is off by default, and exposes attributes."""
    await _setup_car(hass, car_entry_data)
    state = hass.states.get(CONTROL_ENTITY)
    assert state is not None
    assert state.state == "off"
    attrs = state.attributes
    assert attrs["target_switch"] == CAR_SWITCH
    assert attrs["target_limit"] == CAR_LIMIT
    assert attrs["session_active"] is False
    assert attrs["override_active"] is False
    assert attrs["override_reason"] is None
    assert attrs["stop_hysteresis_count"] == 0
    assert attrs["last_command_time"] is None
    assert attrs["car_charging"] is None
    assert attrs["limit_manually_changed"] is False


async def test_no_charger_switch_configured_no_entity(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Entries without a charger switch get no entity; EV Flow stays advisory."""
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(CONTROL_ENTITY) is None
    assert f"{entry.entry_id}_switch" not in hass.data[DOMAIN]


async def test_switch_resolves_charger_entities_from_options(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Options charger entities override the config-entry data."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **entry_data,
            CONF_CHARGER_SWITCH: "switch.old_charging",
            CONF_CHARGER_LIMIT: "number.old_limit",
        },
        options={CONF_CHARGER_SWITCH: CAR_SWITCH, CONF_CHARGER_LIMIT: CAR_LIMIT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    switch = hass.data[DOMAIN][f"{entry.entry_id}_switch"]
    assert switch._charger_switch == CAR_SWITCH
    assert switch._charger_limit == CAR_LIMIT
    state = hass.states.get(CONTROL_ENTITY)
    assert state.attributes["target_switch"] == CAR_SWITCH
    assert state.attributes["target_limit"] == CAR_LIMIT


async def test_switch_configured_via_options_only(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Legacy entries (no charger in data) work when options provide them."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data,
        options={CONF_CHARGER_SWITCH: CAR_SWITCH},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    switch = hass.data[DOMAIN][f"{entry.entry_id}_switch"]
    assert switch._charger_switch == CAR_SWITCH
    assert switch._charger_limit is None
    assert hass.states.get(CONTROL_ENTITY) is not None


async def test_options_flow_adds_charger_to_legacy_entry(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Adding charger pickers via options reloads the entry with a switch."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, unique_id=entry_data[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(CONTROL_ENTITY) is None

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_CHARGER_SWITCH: CAR_SWITCH, CONF_CHARGER_LIMIT: CAR_LIMIT},
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # The options update reloaded the entry; the switch platform now sets up.
    assert hass.states.get(CONTROL_ENTITY) is not None
    switch = hass.data[DOMAIN][f"{entry.entry_id}_switch"]
    assert switch._charger_switch == CAR_SWITCH
    assert switch._charger_limit == CAR_LIMIT


async def test_control_off_never_commands_car(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """By default the car must not charge: no commands while control is off."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "40")
    await hass.async_block_till_done()
    # Plan says charge this hour, car is idle — still no commands.
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    switch._evaluate(dt_util.utcnow() + timedelta(hours=2))
    await hass.async_block_till_done()
    hass.states.async_set(CAR_SWITCH, "on")
    await hass.async_block_till_done()

    assert calls == []
    state = hass.states.get(CONTROL_ENTITY)
    assert state.state == "off"
    # Advisory attributes still track the plan and the car while off.
    assert state.attributes["planned_kwh_this_hour"] == 5.0
    assert state.attributes["car_charging"] is True


# ---------------------------------------------------------------------------
# Session start
# ---------------------------------------------------------------------------


async def test_turn_on_starts_session_limit_then_start(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Plan says charge + car idle + control on → limit push, then start."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "40")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    assert calls == []

    await switch.async_turn_on()
    await hass.async_block_till_done()

    # One wake-up per session: limit and start together, limit first.
    assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]
    assert calls[0][1] == {"entity_id": CAR_LIMIT, "value": 80.0}
    assert calls[1][1] == {"entity_id": CAR_SWITCH}
    assert switch._session_active is True
    assert switch._commanded_state is True

    state = hass.states.get(CONTROL_ENTITY)
    assert state.state == "on"
    assert state.attributes["session_active"] is True
    assert state.attributes["last_command_time"] is not None
    assert state.attributes["planned_kwh_this_hour"] == 5.0


async def test_below_charge_threshold_no_start(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Planned kWh below CHARGE_THRESHOLD_KWH does not trigger a start."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=0.05)
    await hass.async_block_till_done()

    await switch.async_turn_on()
    await hass.async_block_till_done()

    assert calls == []
    assert switch._session_active is False
    state = hass.states.get(CONTROL_ENTITY)
    assert state.attributes["planned_kwh_this_hour"] == 0.05


async def test_no_plan_no_commands(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Without a published plan EV Flow stays hands off."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    # Simulate "no plan published": empty attributes, state "none".
    plan_sensor = hass.data[DOMAIN][f"{entry.entry_id}_plan"]
    plan_sensor._attr_extra_state_attributes = {}
    plan_sensor._attr_native_value = "none"
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    hass.states.async_set(CAR_SWITCH, "off")
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()

    assert calls == []
    assert switch._session_active is False


@pytest.mark.parametrize("car_state", ["unknown", "unavailable"])
async def test_unknown_car_state_no_commands(
    hass: HomeAssistant, car_entry_data: dict, car_state: str
) -> None:
    """An unknown car state never triggers blind commands."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, car_state)
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()

    await switch.async_turn_on()
    await hass.async_block_till_done()

    assert calls == []


# ---------------------------------------------------------------------------
# Plug sensor gate
# ---------------------------------------------------------------------------


async def test_start_blocked_until_plugged_in(
    hass: HomeAssistant, plug_entry_data: dict
) -> None:
    """Plan says charge but the cable is out: no start until plugged in."""
    entry, switch = await _setup_car(hass, plug_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(PLUG_SENSOR, "off")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()

    await switch.async_turn_on()
    await hass.async_block_till_done()
    assert calls == []
    assert switch._session_active is False
    state = hass.states.get(CONTROL_ENTITY)
    assert state.attributes["plugged_in"] is False

    # Plugging in fires an event: evaluation runs and the start goes out.
    hass.states.async_set(PLUG_SENSOR, "on")
    await hass.async_block_till_done()
    assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]
    assert switch._session_active is True
    assert hass.states.get(CONTROL_ENTITY).attributes["plugged_in"] is True


async def test_start_blocked_when_plug_sensor_unavailable(
    hass: HomeAssistant, plug_entry_data: dict
) -> None:
    """An unreadable plug sensor blocks starts: when in doubt, don't wake."""
    entry, switch = await _setup_car(hass, plug_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(PLUG_SENSOR, "unavailable")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()

    await switch.async_turn_on()
    await hass.async_block_till_done()
    assert calls == []
    assert hass.states.get(CONTROL_ENTITY).attributes["plugged_in"] is None


async def test_stop_not_gated_by_plug_sensor(
    hass: HomeAssistant, plug_entry_data: dict
) -> None:
    """The plug gate only blocks starts; stops still go out when unplugged."""
    entry, switch = await _setup_car(hass, plug_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "80")
        hass.states.async_set(BATTERY, "40")
        hass.states.async_set(PLUG_SENSOR, "on")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=5.0, now=T0)
        await hass.async_block_till_done()
        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]

        hass.states.async_set(CAR_SWITCH, "on")
        await hass.async_block_till_done()
        # Cable pulled mid-session; the plan now says no charge.
        hass.states.async_set(PLUG_SENSOR, "off")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=0.0, now=T0)
        await hass.async_block_till_done()

        clock[0] = T0 + timedelta(minutes=16)
        for _ in range(3):
            switch._evaluate(clock[0])
        await hass.async_block_till_done()

    assert len(_services_of(calls, "switch.turn_off")) == 1


# ---------------------------------------------------------------------------
# Session stop: hysteresis + cooldown
# ---------------------------------------------------------------------------


async def test_stop_after_hysteresis_and_cooldown(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Stop needs 3 consecutive no-charge readings AND the cooldown passed."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "80")
        hass.states.async_set(BATTERY, "40")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=5.0, now=T0)
        await hass.async_block_till_done()
        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]

        # The car starts charging (coordinator poll catches up).
        hass.states.async_set(CAR_SWITCH, "on")
        await hass.async_block_till_done()

        # Plan now says no charge: first no-charge reading.
        _set_plan(hass, entry, kwh=0.0, now=T0)
        await hass.async_block_till_done()
        assert switch._stop_hysteresis == 1
        assert _services_of(calls, "switch.turn_off") == []

        # 10 minutes later: hysteresis grows, but the cooldown blocks the stop.
        clock[0] = T0 + timedelta(minutes=10)
        switch._evaluate(clock[0])
        assert switch._stop_hysteresis == 2
        switch._evaluate(clock[0])
        assert switch._stop_hysteresis == 3
        assert _services_of(calls, "switch.turn_off") == []

        # 16 minutes: cooldown passed and hysteresis reached → stop.
        clock[0] = T0 + timedelta(minutes=16)
        switch._evaluate(clock[0])
        await hass.async_block_till_done()
        assert len(_services_of(calls, "switch.turn_off")) == 1
        assert _services_of(calls, "switch.turn_off")[0]["entity_id"] == CAR_SWITCH
        assert switch._session_active is False
        assert switch._stop_hysteresis == 0


async def test_hysteresis_flapping_never_stops(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """A plan flapping between charge and no-charge never reaches the threshold."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "on")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "40")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()

    await switch.async_turn_on()
    await hass.async_block_till_done()
    # Car is already charging and the plan says charge: nothing to do.
    assert calls == []

    # Never three consecutive no-charge readings.
    for kwh in [0.0, 5.0, 0.0, 5.0, 0.0, 0.0, 5.0, 0.0, 5.0, 0.0]:
        _set_plan(hass, entry, kwh=kwh)
        await hass.async_block_till_done()

    assert _services_of(calls, "switch.turn_off") == []
    assert switch._stop_hysteresis <= 2


# ---------------------------------------------------------------------------
# Manual override
# ---------------------------------------------------------------------------


async def test_manual_stop_triggers_override_and_blocks_start(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """An external stop (low SoC) activates the override; no restart follows."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    # Car is already charging when control is enabled (accepted as-is).
    hass.states.async_set(CAR_SWITCH, "on")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "40")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()
    assert calls == []
    assert switch._override_active is False

    # The user stops charging externally (SoC far below the limit).
    hass.states.async_set(CAR_SWITCH, "off")
    await hass.async_block_till_done()
    assert switch._override_active is True
    assert switch._override_reason == "manual_stop"

    # Even with the plan saying charge, EV Flow does not send start.
    _set_plan(hass, entry, kwh=6.0)
    await hass.async_block_till_done()
    switch._evaluate(dt_util.utcnow() + timedelta(minutes=20))
    await hass.async_block_till_done()
    assert calls == []
    assert switch._override_active is True

    state = hass.states.get(CONTROL_ENTITY)
    assert state.attributes["override_active"] is True
    assert state.attributes["override_reason"] == "manual_stop"


async def test_native_finish_at_limit_is_not_override(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """The car stopping at its charge limit is a normal session end."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "80")
        hass.states.async_set(BATTERY, "40")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=5.0, now=T0)
        await hass.async_block_till_done()
        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert switch._session_active is True

        hass.states.async_set(CAR_SWITCH, "on")
        await hass.async_block_till_done()
        # The car charged up to its limit (80) and stopped on its own.
        hass.states.async_set(BATTERY, "79")
        clock[0] = T0 + timedelta(minutes=16)
        hass.states.async_set(CAR_SWITCH, "off")
        await hass.async_block_till_done()

    assert switch._override_active is False
    assert switch._session_active is False
    assert switch._commanded_state is False
    assert _services_of(calls, "switch.turn_off") == []


async def test_initial_observation_accepted_then_change_detected(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Startup accepts the car's state; a later external change overrides."""
    hass.states.async_set(CAR_SWITCH, "on")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "40")
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()
    # Car charging + plan says charge: consistent, no override, no commands.
    assert switch._override_active is False
    assert calls == []

    # A later external stop (low SoC) is detected as manual.
    hass.states.async_set(CAR_SWITCH, "off")
    await hass.async_block_till_done()
    assert switch._override_active is True
    assert switch._override_reason == "manual_stop"


async def test_override_clears_on_timeout(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """The override auto-clears once OVERRIDE_TIMEOUT has elapsed."""
    entry, switch = await _setup_car(hass, car_entry_data)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "80")
        await hass.async_block_till_done()
        await switch.async_turn_on()
        await hass.async_block_till_done()

        # User starts charging externally → override.
        hass.states.async_set(CAR_SWITCH, "on")
        await hass.async_block_till_done()
        assert switch._override_active is True
        assert switch._override_reason == "manual_start"

        clock[0] = T0 + timedelta(hours=3)
        switch._evaluate(clock[0])
        assert switch._override_active is True

        clock[0] = T0 + timedelta(hours=4, minutes=1)
        switch._evaluate(clock[0])
        assert switch._override_active is False


async def test_override_clears_when_state_matches_plan(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Car state aligning with the plan clears the override."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=0.0)
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()

    # User starts charging while the plan says no → override.
    hass.states.async_set(CAR_SWITCH, "on")
    await hass.async_block_till_done()
    assert switch._override_active is True
    assert switch._override_reason == "manual_start"

    # Plan now also says charge: state matches plan → override clears.
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    assert switch._override_active is False
    # The car is already charging, so no start command is needed.
    assert calls == []


async def test_override_clears_on_window_boundary(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """A new charge window starting clears the override."""
    entry, switch = await _setup_car(hass, car_entry_data)
    _freeze_plan(hass, entry)

    now = dt_util.utcnow()
    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=0.0, now=now)
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()

    hass.states.async_set(CAR_SWITCH, "on")
    await hass.async_block_till_done()
    assert switch._override_active is True

    # A charge window opens around now → boundary clears the override.
    windows = [
        {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
            "kwh": 3.0,
        }
    ]
    _set_plan(hass, entry, kwh=0.0, windows=windows, now=now)
    await hass.async_block_till_done()
    assert switch._override_active is False


async def test_clear_override_service(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """The clear_override service clears overrides, targeted or not."""
    entry, switch = await _setup_car(hass, car_entry_data)
    await switch.async_turn_on()
    await hass.async_block_till_done()

    def activate() -> None:
        switch._override_active = True
        switch._override_reason = "manual_stop"
        switch._override_since = dt_util.utcnow()
        switch._limit_manual = True

    # Targeted at a different entity: nothing happens.
    activate()
    await hass.services.async_call(
        DOMAIN, "clear_override", {"entity_id": "switch.other"}, blocking=True
    )
    await hass.async_block_till_done()
    assert switch._override_active is True

    # Targeted at our switch: cleared, and the manual limit flag resets.
    await hass.services.async_call(
        DOMAIN, "clear_override", {"entity_id": CONTROL_ENTITY}, blocking=True
    )
    await hass.async_block_till_done()
    assert switch._override_active is False
    assert switch._limit_manual is False

    # Untargeted: clears all EV Flow switches.
    activate()
    await hass.services.async_call(DOMAIN, "clear_override", {}, blocking=True)
    await hass.async_block_till_done()
    assert switch._override_active is False
    assert switch._limit_manual is False


# ---------------------------------------------------------------------------
# Manual charge limit
# ---------------------------------------------------------------------------


async def test_manual_limit_change_skips_limit_push(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """A manually changed limit is respected; the service resets the flag."""
    hass.states.async_set(CAR_LIMIT, "80")  # baseline before setup
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(BATTERY, "40")
    await hass.async_block_till_done()

    # The user changes the limit in the car's app.
    hass.states.async_set(CAR_LIMIT, "90")
    await hass.async_block_till_done()
    assert switch._limit_manual is True

    # Session start pushes only the start command, not the limit.
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()
    assert [name for name, _ in calls] == ["switch.turn_on"]

    # The clear_override service returns limit control to EV Flow.
    await hass.services.async_call(DOMAIN, "clear_override", {}, blocking=True)
    await hass.async_block_till_done()
    assert switch._limit_manual is False
    # No extra commands were triggered by the service call itself.
    assert [name for name, _ in calls] == ["switch.turn_on"]


# ---------------------------------------------------------------------------
# Control switch off / restore
# ---------------------------------------------------------------------------


async def test_turn_off_disengages_without_commanding_car(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Turning control off sends no car command and blocks future ones."""
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "40")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    await switch.async_turn_on()
    await hass.async_block_till_done()
    assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]

    switch._override_active = True
    switch._override_reason = "manual_stop"
    await switch.async_turn_off()
    await hass.async_block_till_done()

    assert switch._control_enabled is False
    assert switch._session_active is False
    assert switch._override_active is False
    assert hass.states.get(CONTROL_ENTITY).state == "off"
    # The car is not stopped by disengaging.
    assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]

    # Later plan/car changes trigger no commands either.
    _set_plan(hass, entry, kwh=0.0)
    await hass.async_block_till_done()
    hass.states.async_set(CAR_SWITCH, "on")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()
    switch._evaluate(dt_util.utcnow() + timedelta(hours=1))
    await hass.async_block_till_done()
    assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]


async def test_control_state_restored_after_restart(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """A previously enabled control switch is restored on; default is off."""
    hass.states.async_set(CAR_SWITCH, "on")
    hass.states.async_set(CAR_LIMIT, "80")
    mock_restore_cache(hass, [State(CONTROL_ENTITY, "on")])
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)

    assert switch._control_enabled is True
    assert hass.states.get(CONTROL_ENTITY).state == "on"
    # Initial observation accepted the running car as the baseline: no
    # override, and no commands (the car is already charging).
    assert switch._commanded_state is True
    assert switch._override_active is False
    assert calls == []


async def test_control_via_switch_service(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """The entity turns on/off through HA's switch service layer."""
    await _setup_car(hass, car_entry_data)
    assert await async_setup_component(hass, "switch", {})

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": CONTROL_ENTITY}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(CONTROL_ENTITY).state == "on"

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": CONTROL_ENTITY}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(CONTROL_ENTITY).state == "off"


# ---------------------------------------------------------------------------
# Plan reading
# ---------------------------------------------------------------------------


async def test_read_plan_hour_indexing_windows_and_validity(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """_read_plan maps the current hour, windows, and validity correctly."""
    entry, switch = await _setup_car(hass, car_entry_data)
    _freeze_plan(hass, entry)

    # No published plan (empty attributes) → invalid.
    plan_sensor = hass.data[DOMAIN][f"{entry.entry_id}_plan"]
    plan_sensor._attr_extra_state_attributes = {}
    plan_sensor._attr_native_value = "none"
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    planned, charge_now, in_window, next_start, valid = switch._read_plan(
        dt_util.utcnow()
    )
    assert valid is False
    assert charge_now is False

    now = dt_util.utcnow().replace(microsecond=0)
    start = now - timedelta(hours=2)
    plan = [0.0] * 168
    plan[2] = 5.0  # the current hour at `now`
    plan[3] = 0.05  # the next hour: below the charge threshold
    windows = [
        {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        }
    ]
    next_iso = (now + timedelta(hours=3)).isoformat()
    _set_plan(
        hass,
        entry,
        plan=plan,
        forecast_start=start,
        windows=windows,
        next_start=next_iso,
        now=now,
    )
    await hass.async_block_till_done()

    planned, charge_now, in_window, next_start, valid = switch._read_plan(now)
    assert valid is True
    assert planned == 5.0
    assert charge_now is True
    assert in_window is True
    assert next_start == next_iso

    # One hour later: below-threshold hour, outside the window.
    planned, charge_now, in_window, _, valid = switch._read_plan(
        now + timedelta(hours=1)
    )
    assert valid is True
    assert planned == 0.05
    assert charge_now is False
    assert in_window is False

    # Well past the window end.
    _, _, in_window, _, _ = switch._read_plan(now + timedelta(hours=2))
    assert in_window is False


# ---------------------------------------------------------------------------
# Command failures
# ---------------------------------------------------------------------------


async def test_command_failure_does_not_crash(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Failing car services are logged, not raised into the event loop."""

    @callback
    def fail(call) -> None:
        raise RuntimeError("car API down")

    entry, switch = await _setup_car(hass, car_entry_data)
    # Register after setup: the switch component loads during forwarding and
    # would otherwise overwrite these handlers with its own entity services.
    hass.services.async_register("number", "set_value", fail)
    hass.services.async_register("switch", "turn_on", fail)
    _freeze_plan(hass, entry)
    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    await hass.async_block_till_done()
    _set_plan(hass, entry, kwh=5.0)
    await hass.async_block_till_done()

    await switch.async_turn_on()
    await hass.async_block_till_done()  # must not raise
    assert switch._session_active is True  # optimistic bookkeeping


async def test_stop_command_failure_does_not_crash(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """A failing stop command is logged, not raised."""

    @callback
    def fail(call) -> None:
        raise RuntimeError("car API down")

    entry, switch = await _setup_car(hass, car_entry_data)
    hass.services.async_register("switch", "turn_off", fail)

    switch._command_stop(dt_util.utcnow())
    await hass.async_block_till_done()  # must not raise
    assert switch._session_active is False
    assert switch._commanded_state is False


# ---------------------------------------------------------------------------
# Malformed input robustness
# ---------------------------------------------------------------------------


async def test_malformed_plan_and_unparseable_states(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Malformed plan attributes and unparseable states never crash."""
    entry, switch = await _setup_car(hass, car_entry_data)
    _freeze_plan(hass, entry)
    plan_sensor = hass.data[DOMAIN][f"{entry.entry_id}_plan"]
    now = dt_util.utcnow()

    # Unparseable forecast start and malformed window entries.
    plan_sensor._attr_extra_state_attributes = {
        "forecast_start": "not-a-date",
        "charge_plan": [1.0] * 168,
        "windows": [{"start": "bad"}, {"end": "also-bad"}, "not-a-dict"],
        "next_charge_start": None,
    }
    plan_sensor._attr_native_value = "none"
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()

    planned, charge_now, in_window, next_start, valid = switch._read_plan(now)
    assert valid is True
    assert planned == 0.0
    assert charge_now is False
    assert in_window is False
    assert next_start is None

    # Missing next_charge_start attribute falls back to the sensor state.
    plan_sensor._attr_extra_state_attributes = {
        "forecast_start": (now - timedelta(hours=2)).isoformat(),
        "charge_plan": [0.0] * 168,
        "windows": [],
    }
    plan_sensor._attr_native_value = "2026-01-05T15:00:00+00:00"
    plan_sensor.async_write_ha_state()
    await hass.async_block_till_done()
    *_, next_start, valid = switch._read_plan(now)
    assert valid is True
    assert next_start == "2026-01-05T15:00:00+00:00"

    # Unparseable limit and battery states read as None.
    hass.states.async_set(CAR_LIMIT, "not-a-number")
    hass.states.async_set(BATTERY, "not-a-number")
    await hass.async_block_till_done()
    assert switch._read_limit() is None
    assert switch._read_battery_soc() is None

    # A naive datetime is normalized, not crashed on.
    switch._evaluate(datetime(2026, 1, 5, 12, 0))


# ---------------------------------------------------------------------------
# Command rejection vs. manual override
# ---------------------------------------------------------------------------


async def test_unconfirmed_command_rejection_is_not_manual_override(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Car never confirms a command → rejection, not a manual override.

    Models the live incident: EV Flow commands start, the car's own charging
    profile reverts it before any poll confirms the on-state. When the
    cooldown expires and the deviation is evaluated, EV Flow must recognize
    a rejection (re-baseline, no override) rather than flagging manual_stop.
    """
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "80")
        hass.states.async_set(BATTERY, "40")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=5.0, now=T0)
        await hass.async_block_till_done()

        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]
        assert switch._commanded_state is True
        assert switch._command_confirmed is False

        # The car never turns on — polls keep reading "off" (the car's
        # profile reverted the command). Cooldown still running.
        clock[0] = T0 + timedelta(minutes=10)
        switch._evaluate(clock[0])
        assert switch._override_active is False
        assert switch._last_command_rejected is None

        # Cooldown expires; the deviation is now evaluated. The command was
        # never confirmed → rejection, not manual override.
        clock[0] = T0 + timedelta(minutes=16)
        switch._evaluate(clock[0])
        await hass.async_block_till_done()

        assert switch._override_active is False
        assert switch._last_command_rejected is not None
        assert switch._commanded_state is False  # re-baselined to reality
        assert switch._session_active is False

        switch.async_write_ha_state()
        state = hass.states.get(CONTROL_ENTITY)
        assert state.attributes["override_active"] is False
        assert state.attributes["last_command_rejected"] is not None


async def test_confirmed_then_reversed_is_manual_override(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Car confirms the command, then deviates → genuine manual override.

    The command took effect (a poll saw the car in the commanded state), so
    a later deviation is a real external action, not a rejection.
    """
    entry, switch = await _setup_car(hass, car_entry_data)
    _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "80")
        hass.states.async_set(BATTERY, "40")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=5.0, now=T0)
        await hass.async_block_till_done()

        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert switch._command_confirmed is False

        # The car confirms: a poll sees it charging.
        hass.states.async_set(CAR_SWITCH, "on")
        await hass.async_block_till_done()
        assert switch._command_confirmed is True

        # The user stops charging externally (SoC well below the limit).
        clock[0] = T0 + timedelta(minutes=20)
        hass.states.async_set(CAR_SWITCH, "off")
        await hass.async_block_till_done()

        assert switch._override_active is True
        assert switch._override_reason == "manual_stop"
        assert switch._last_command_rejected is None


async def test_limit_poll_lag_during_cooldown_not_flagged_manual(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """Limit entity lagging behind an EV Flow push is not flagged manual.

    After EV Flow pushes the target SoC, the number entity still reads the
    old value until the next coordinator poll. Evaluations inside the
    cooldown window must not flag limit_manually_changed — that lag is not
    a manual change.
    """
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0) as clock:
        # Car limit is at 50; EV Flow's target is the default 80.
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(CAR_LIMIT, "50")
        hass.states.async_set(BATTERY, "40")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=5.0, now=T0)
        await hass.async_block_till_done()

        await switch.async_turn_on()
        await hass.async_block_till_done()
        # EV Flow pushed limit=80; _expected_limit updated optimistically.
        assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]
        assert switch._expected_limit == 80.0
        # The entity still reads 50 (poll lag).
        assert switch._read_limit() == 50.0

        # Evaluations inside the cooldown window: poll lag, not manual.
        clock[0] = T0 + timedelta(minutes=5)
        switch._evaluate(clock[0])
        assert switch._limit_manual is False

        clock[0] = T0 + timedelta(minutes=10)
        switch._evaluate(clock[0])
        assert switch._limit_manual is False

        # The poll catches up: the entity now reads the pushed value.
        hass.states.async_set(CAR_LIMIT, "80")
        await hass.async_block_till_done()
        clock[0] = T0 + timedelta(minutes=16)
        switch._evaluate(clock[0])
        assert switch._limit_manual is False


async def test_genuine_manual_limit_change_after_settle_detected(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """A limit changed by the user after settle time is flagged manual."""
    hass.states.async_set(CAR_LIMIT, "80")  # baseline before setup
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)
    _freeze_plan(hass, entry)

    with fake_clock(T0):
        hass.states.async_set(CAR_SWITCH, "off")
        hass.states.async_set(BATTERY, "40")
        await hass.async_block_till_done()
        _set_plan(hass, entry, kwh=0.0, now=T0)
        await hass.async_block_till_done()

        await switch.async_turn_on()
        await hass.async_block_till_done()
        assert calls == []  # plan says no charge, car is off: nothing to do
        assert switch._limit_manual is False

        # No recent command — cooldown has never been armed. The user
        # changes the limit in the car's app.
        hass.states.async_set(CAR_LIMIT, "90")
        await hass.async_block_till_done()
        assert switch._limit_manual is True


# ---------------------------------------------------------------------------
# Test charging session (evflow.test_charge service)
# ---------------------------------------------------------------------------

PLAN_ENTITY = "sensor.mock_title_charge_plan"


async def test_test_charge_service_runs_session_through_normal_path(
    hass: HomeAssistant, car_entry_data: dict
) -> None:
    """The service injects a plan window; the switch starts and stops on it.

    Real time is used throughout (the expiry timer is a real point-in-time
    timer); cooldown is exercised by passing explicit `now` values to
    _evaluate, as the other tests do.
    """
    # SOC above target: the normal plan never charges on its own.
    hass.states.async_set(CAR_SWITCH, "off")
    hass.states.async_set(CAR_LIMIT, "80")
    hass.states.async_set(BATTERY, "95")
    entry, switch = await _setup_car(hass, car_entry_data)
    calls = _mock_car_services(hass)

    await switch.async_turn_on()
    await hass.async_block_till_done()
    assert calls == []

    # The service injects a test window into the charge plan...
    await hass.services.async_call(
        DOMAIN,
        "test_charge",
        {"kwh": 1.0, "duration_minutes": 10},
        blocking=True,
    )
    await hass.async_block_till_done()

    # ...and the switch executes it like any plan-driven start: one
    # wake-up, limit first, then start.
    assert [name for name, _ in calls] == ["number.set_value", "switch.turn_on"]
    assert calls[0][1] == {"entity_id": CAR_LIMIT, "value": 80.0}
    assert calls[1][1] == {"entity_id": CAR_SWITCH}
    assert switch._session_active is True

    # The car confirms the start.
    hass.states.async_set(CAR_SWITCH, "on")
    await hass.async_block_till_done()

    # When the window expires the plan reverts to "no charge". The plan
    # state write re-evaluates the switch (hysteresis 1), but the command
    # cooldown from the start still blocks a stop.
    plan_state = hass.states.get(PLAN_ENTITY)
    test_window = next(
        w for w in plan_state.attributes["windows"] if w.get("test")
    )
    end = datetime.fromisoformat(test_window["end"])
    async_fire_time_changed(hass, end + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert not any(name == "switch.turn_off" for name, _ in calls)
    assert switch._stop_hysteresis >= 1

    # After the cooldown, consecutive "no charge" evaluations reach the
    # hysteresis threshold and the switch stops the session.
    later = dt_util.utcnow() + timedelta(minutes=16)
    switch._evaluate(later)
    switch._evaluate(later)
    await hass.async_block_till_done()
    assert [name for name, _ in calls].count("switch.turn_off") == 1
    assert _services_of(calls, "switch.turn_off")[0]["entity_id"] == CAR_SWITCH
    assert switch._session_active is False
