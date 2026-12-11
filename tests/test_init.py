"""Basic tests for EV Flow setup."""

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.evflow.const import DOMAIN


async def test_setup_entry(hass: HomeAssistant) -> None:
    """Test that a config entry sets up and unloads cleanly."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state.name == "LOADED"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state.name == "NOT_LOADED"


async def test_options_update_reloads_entry(hass: HomeAssistant) -> None:
    """Changing options reloads the config entry so the plan uses new settings."""
    from unittest.mock import AsyncMock, patch

    from custom_components.evflow.const import (
        CONF_BATTERY_SENSOR,
        CONF_PRICE_SENSOR,
        DOMAIN,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_BATTERY_SENSOR: "sensor.enyaq_battery_level",
            CONF_PRICE_SENSOR: "sensor.energi_data_service",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload",
        new=AsyncMock(return_value=True),
    ) as reload_mock:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "target_soc": 90.0}
        )
        await hass.async_block_till_done()
        reload_mock.assert_awaited()
