"""Config flow for EV Flow."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.helpers import selector

from .const import (
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_SENSOR,
    CONF_CHARGER_POWER_KW,
    CONF_FUTURE_PRICE_PREMIUM,
    CONF_MIN_SOC,
    CONF_NAME,
    CONF_PLANNER,
    CONF_PRICE_SENSOR,
    CONF_TARGET_SOC,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_CHARGER_POWER_KW,
    DEFAULT_FUTURE_PRICE_PREMIUM,
    DEFAULT_MIN_SOC,
    DEFAULT_NAME,
    DEFAULT_PLANNER,
    DEFAULT_TARGET_SOC,
    DOMAIN,
    PLANNER_HEURISTIC,
    PLANNER_LP,
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
        vol.Required(CONF_BATTERY_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
        vol.Required(CONF_PRICE_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
    }
)


class EvFlowConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for EV Flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_BATTERY_SENSOR])
            self._abort_if_unique_id_configured()
            title = user_input.get(CONF_NAME) or DEFAULT_NAME
            return self.async_create_entry(title=title, data=user_input)

        return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA)

    @staticmethod
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> EvFlowOptionsFlow:
        """Get the options flow for this handler."""
        return EvFlowOptionsFlow()


class EvFlowOptionsFlow(OptionsFlow):
    """Handle EV Flow options: charging targets and charger power."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        options = {**self.config_entry.options}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_TARGET_SOC,
                    default=options.get(CONF_TARGET_SOC, DEFAULT_TARGET_SOC),
                ): vol.All(vol.Coerce(float), vol.Range(min=10, max=100)),
                vol.Optional(
                    CONF_MIN_SOC,
                    default=options.get(CONF_MIN_SOC, DEFAULT_MIN_SOC),
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
                vol.Optional(
                    CONF_CHARGER_POWER_KW,
                    default=options.get(
                        CONF_CHARGER_POWER_KW, DEFAULT_CHARGER_POWER_KW
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=22)),
                vol.Optional(
                    CONF_FUTURE_PRICE_PREMIUM,
                    default=options.get(
                        CONF_FUTURE_PRICE_PREMIUM, DEFAULT_FUTURE_PRICE_PREMIUM
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=1.0)),
                vol.Optional(
                    CONF_BATTERY_CAPACITY_KWH,
                    default=options.get(
                        CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=500)),
                vol.Optional(
                    CONF_PLANNER,
                    default=options.get(CONF_PLANNER, DEFAULT_PLANNER),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=PLANNER_HEURISTIC, label="Heuristic (windows)"
                            ),
                            selector.SelectOptionDict(
                                value=PLANNER_LP, label="LP min-cost (scipy)"
                            ),
                        ]
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
