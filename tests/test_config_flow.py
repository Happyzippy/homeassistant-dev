"""Tests for the EV Flow config flow."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.evflow.const import (
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_SENSOR,
    CONF_CHARGER_LIMIT,
    CONF_CHARGER_POWER_KW,
    CONF_CHARGER_SWITCH,
    CONF_FUTURE_PRICE_PREMIUM,
    CONF_MIN_SOC,
    CONF_NAME,
    CONF_PLANNER,
    CONF_PLUG_SENSOR,
    CONF_TARGET_SOC,
    DOMAIN,
    PLANNER_LP,
)


async def test_user_flow_creates_entry(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Test the happy path: sensors, charger entities, name, entry created."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], entry_data
    )
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "charger"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CHARGER_SWITCH: "switch.enyaq_charging",
            CONF_CHARGER_LIMIT: "number.enyaq_charge_limit",
            CONF_PLUG_SENSOR: "binary_sensor.enyaq_charging_cable",
        },
    )
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "name"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "EV Flow"
    assert result["data"] == {
        **entry_data,
        CONF_CHARGER_SWITCH: "switch.enyaq_charging",
        CONF_CHARGER_LIMIT: "number.enyaq_charge_limit",
        CONF_PLUG_SENSOR: "binary_sensor.enyaq_charging_cable",
        CONF_NAME: "EV Flow",
    }


async def test_user_flow_charger_limit_optional(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The charge limit picker is optional; the charging switch is not."""
    import voluptuous as vol

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], entry_data
    )
    await hass.async_block_till_done()
    assert result["step_id"] == "charger"

    # Missing the required charging switch is rejected
    with pytest.raises(vol.Invalid):
        await hass.config_entries.flow.async_configure(result["flow_id"], {})

    # Without the optional limit the flow continues to the name step
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CHARGER_SWITCH: "switch.enyaq_charging"}
    )
    await hass.async_block_till_done()
    assert result["step_id"] == "name"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CHARGER_SWITCH] == "switch.enyaq_charging"
    assert CONF_CHARGER_LIMIT not in result["data"]


async def test_user_flow_with_name_sets_title(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """A custom car name becomes the config entry title."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], entry_data
    )
    await hass.async_block_till_done()
    assert result["step_id"] == "charger"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CHARGER_SWITCH: "switch.enyaq_charging"}
    )
    await hass.async_block_till_done()
    assert result["step_id"] == "name"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Zoe"}
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Zoe"
    assert result["data"][CONF_NAME] == "Zoe"


async def test_device_name_missing_device_returns_none(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """An entity whose device was removed yields no name."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.evflow.config_flow import _device_name_for_entity

    dummy = MockConfigEntry(domain=DOMAIN, data=entry_data)
    dummy.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=dummy.entry_id,
        identifiers={(DOMAIN, "ghost")},
        name="Ghost",
    )
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "orphan", device_id=device.id,
        suggested_object_id="orphan",
    )
    dr.async_get(hass).async_remove_device(device.id)
    assert _device_name_for_entity(hass, "sensor.orphan") is None


async def test_user_flow_name_defaults_to_battery_device_name(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """The name step is pre-filled from the battery sensor's device name."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    dummy = MockConfigEntry(domain=DOMAIN, data=entry_data)
    dummy.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=dummy.entry_id,
        identifiers={(DOMAIN, "car-1")},
        name="Skoda Enyaq",
    )
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "battery-unique-1",
        device_id=device.id,
        suggested_object_id="enyaq_battery_level",
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], entry_data
    )
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "charger"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CHARGER_SWITCH: "switch.enyaq_charging"}
    )
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "name"

    # Submitting without a name takes the device-name default
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Skoda Enyaq chargescheduler"
    assert result["data"][CONF_NAME] == "Skoda Enyaq chargescheduler"


async def test_duplicate_car_aborts(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Test that configuring the same car twice aborts."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, unique_id=entry_data[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], entry_data
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_options_flow(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Options flow stores charging targets and charger power."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, unique_id=entry_data[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_SOC: 90.0,
            CONF_MIN_SOC: 30.0,
            CONF_CHARGER_POWER_KW: 7.4,
            CONF_FUTURE_PRICE_PREMIUM: 0.1,
            CONF_BATTERY_CAPACITY_KWH: 60.0,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARGET_SOC] == 90.0
    assert result["data"][CONF_MIN_SOC] == 30.0
    assert result["data"][CONF_CHARGER_POWER_KW] == 7.4
    assert result["data"][CONF_FUTURE_PRICE_PREMIUM] == 0.1
    assert result["data"][CONF_BATTERY_CAPACITY_KWH] == 60.0


# ---------------------------------------------------------------------------
# Validation and boundary tests (Issue #9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field,value,valid",
    [
        (CONF_TARGET_SOC, 10.0, True),
        (CONF_TARGET_SOC, 100.0, True),
        (CONF_TARGET_SOC, 9.0, False),
        (CONF_TARGET_SOC, 101.0, False),
        (CONF_MIN_SOC, 0.0, True),
        (CONF_MIN_SOC, 100.0, True),
        (CONF_MIN_SOC, -1.0, False),
        (CONF_CHARGER_POWER_KW, 1.0, True),
        (CONF_CHARGER_POWER_KW, 22.0, True),
        (CONF_CHARGER_POWER_KW, 0.0, False),
        (CONF_CHARGER_POWER_KW, 23.0, False),
        (CONF_FUTURE_PRICE_PREMIUM, 0.0, True),
        (CONF_FUTURE_PRICE_PREMIUM, 1.0, True),
        (CONF_FUTURE_PRICE_PREMIUM, -0.1, False),
        (CONF_FUTURE_PRICE_PREMIUM, 1.1, False),
        (CONF_BATTERY_CAPACITY_KWH, 1.0, True),
        (CONF_BATTERY_CAPACITY_KWH, 500.0, True),
        (CONF_BATTERY_CAPACITY_KWH, 0.0, False),
        (CONF_BATTERY_CAPACITY_KWH, 501.0, False),
    ],
    ids=[
        "target-min", "target-max", "target-below", "target-above",
        "minsoc-min", "minsoc-max", "minsoc-below",
        "power-min", "power-max", "power-below", "power-above",
        "premium-min", "premium-max", "premium-below", "premium-above",
        "capacity-min", "capacity-max", "capacity-below", "capacity-above",
    ],
)
async def test_options_flow_boundary_values(
    hass: HomeAssistant, entry_data: dict, field: str, value: float, valid: bool,
) -> None:
    """Options at min/max are accepted; just outside are rejected."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, unique_id=entry_data[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM

    if valid:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {field: value}
        )
        await hass.async_block_till_done()
        assert result["type"] == FlowResultType.CREATE_ENTRY
    else:
        import voluptuous as vol
        with pytest.raises(vol.Invalid):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {field: value}
            )


async def test_options_flow_planner_selection(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Selecting the LP planner in options is stored correctly."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, unique_id=entry_data[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PLANNER: PLANNER_LP}
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PLANNER] == PLANNER_LP


async def test_options_flow_charger_pickers_prefilled_from_data(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Charger pickers pre-fill from the config-entry data and survive submit."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **entry_data,
            CONF_CHARGER_SWITCH: "switch.enyaq_charging",
            CONF_CHARGER_LIMIT: "number.enyaq_charge_limit",
            CONF_PLUG_SENSOR: "binary_sensor.enyaq_charging_cable",
        },
        unique_id=entry_data[CONF_BATTERY_SENSOR],
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"

    # Submitting without touching the pickers keeps the data values:
    # options submissions replace the whole dict, so the pre-filled
    # defaults must carry them over.
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CHARGER_SWITCH] == "switch.enyaq_charging"
    assert result["data"][CONF_CHARGER_LIMIT] == "number.enyaq_charge_limit"
    assert result["data"][CONF_PLUG_SENSOR] == "binary_sensor.enyaq_charging_cable"


async def test_options_flow_charger_pickers_override(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Submitting new charger entities stores them in options."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**entry_data, CONF_CHARGER_SWITCH: "switch.enyaq_charging"},
        unique_id=entry_data[CONF_BATTERY_SENSOR],
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CHARGER_SWITCH: "switch.other_car_charging",
            CONF_CHARGER_LIMIT: "number.other_car_limit",
            CONF_PLUG_SENSOR: "binary_sensor.other_car_cable",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CHARGER_SWITCH] == "switch.other_car_charging"
    assert result["data"][CONF_CHARGER_LIMIT] == "number.other_car_limit"
    assert result["data"][CONF_PLUG_SENSOR] == "binary_sensor.other_car_cable"


async def test_options_flow_charger_pickers_absent_for_legacy_entry(
    hass: HomeAssistant, entry_data: dict
) -> None:
    """Entries without charger entities get empty optional pickers."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data, unique_id=entry_data[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_CHARGER_SWITCH not in result["data"]
    assert CONF_CHARGER_LIMIT not in result["data"]
    assert CONF_PLUG_SENSOR not in result["data"]
    # The other fields still apply their defaults.
    assert CONF_TARGET_SOC in result["data"]


async def test_user_flow_empty_input_shows_form(hass: HomeAssistant) -> None:
    """Submitting empty user input re-shows the form with errors."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == FlowResultType.FORM

    import voluptuous as vol
    with pytest.raises(vol.Invalid):
        await hass.config_entries.flow.async_configure(result["flow_id"], {})
