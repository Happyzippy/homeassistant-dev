"""Test fixtures for EV Flow."""

import pytest_socket

pytest_plugins = "pytest_homeassistant_custom_component"

# The HA test harness blocks all sockets, but on Windows asyncio's event loop
# self-pipe calls socket.socketpair() with AF_INET and this uv Python build
# has no AF_UNIX, so the harness's unix-socket exemption can't apply.
# Neutralize the block — our tests don't need network isolation.
pytest_socket.disable_socket = lambda *a, **kw: None


import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom integrations in all tests."""
    yield
