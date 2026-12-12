"""Basic tests for EV Flow setup."""

from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.evflow.const import DOMAIN


async def test_setup_entry(hass: HomeAssistant, setup_integration) -> None:
    """Test that a config entry sets up and unloads cleanly."""
    entry = setup_integration
    assert entry.state.name == "LOADED"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state.name == "NOT_LOADED"


async def test_options_update_reloads_entry(
    hass: HomeAssistant, setup_integration
) -> None:
    """Changing options reloads the config entry so the plan uses new settings."""
    entry = setup_integration

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload",
        new=AsyncMock(return_value=True),
    ) as reload_mock:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "target_soc": 90.0}
        )
        await hass.async_block_till_done()
        reload_mock.assert_awaited()
