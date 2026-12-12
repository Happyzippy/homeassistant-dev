"""Test fixtures for EV Flow."""

from datetime import UTC, datetime

import pytest
import pytest_socket
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.evflow.const import (
    CONF_BATTERY_SENSOR,
    CONF_PRICE_SENSOR,
    DOMAIN,
)

pytest_plugins = "pytest_homeassistant_custom_component"

# The HA test harness blocks all sockets, but on Windows asyncio's event loop
# self-pipe calls socket.socketpair() with AF_INET and this uv Python build
# has no AF_UNIX, so the harness's unix-socket exemption can't apply.
# Neutralize the block — our tests don't need network isolation.
pytest_socket.disable_socket = lambda *a, **kw: None

TEST_START = datetime(2026, 1, 5, 6, 0, tzinfo=UTC)  # a Monday 06:00 UTC
TEST_CAPACITY = 77.0


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom integrations in all tests."""
    yield


@pytest.fixture
def entry_data() -> dict:
    """Standard config entry data used across test files."""
    return {
        CONF_BATTERY_SENSOR: "sensor.enyaq_battery_level",
        CONF_PRICE_SENSOR: "sensor.energi_data_service",
    }


@pytest.fixture
def config_entry(entry_data: dict) -> MockConfigEntry:
    """A MockConfigEntry with standard EV Flow data."""
    return MockConfigEntry(domain=DOMAIN, data=entry_data)


@pytest.fixture
async def setup_integration(hass, config_entry: MockConfigEntry):
    """Set up the EV Flow integration and return the config entry."""
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry
