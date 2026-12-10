"""Config flow for EV Flow."""

from __future__ import annotations

from homeassistant.config_entries import ConfigFlow

from .const import DOMAIN


class EvFlowConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for EV Flow."""

    VERSION = 1
