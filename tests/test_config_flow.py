"""Tests for the EV Flow config flow."""

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.evflow.const import (
    CONF_BATTERY_SENSOR,
    CONF_PRICE_SENSOR,
    DOMAIN,
)

USER_INPUT = {
    CONF_BATTERY_SENSOR: "sensor.enyaq_battery_level",
    CONF_PRICE_SENSOR: "sensor.energi_data_service",
}


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    """Test the happy path: form shown, then entry created."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "EV Flow"
    assert result["data"] == USER_INPUT


async def test_duplicate_car_aborts(hass: HomeAssistant) -> None:
    """Test that configuring the same car twice aborts."""
    entry = MockConfigEntry(
        domain=DOMAIN, data=USER_INPUT, unique_id=USER_INPUT[CONF_BATTERY_SENSOR]
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
