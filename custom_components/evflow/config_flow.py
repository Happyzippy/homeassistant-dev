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
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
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
        vol.Required(CONF_BATTERY_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
        vol.Required(CONF_PRICE_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
    }
)

STEP_CHARGER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CHARGER_SWITCH): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="switch")
        ),
        vol.Optional(CONF_CHARGER_LIMIT): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="number")
        ),
        vol.Optional(CONF_PLUG_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="binary_sensor")
        ),
    }
)


def _device_name_for_entity(hass: HomeAssistant, entity_id: str) -> str | None:
    """Name of the device owning the entity, for pre-filling the car name."""
    entity_entry = er.async_get(hass).async_get(entity_id)
    if entity_entry is None or entity_entry.device_id is None:
        return None
    device = dr.async_get(hass).async_get(entity_entry.device_id)
    if device is None:
        return None
    return device.name_by_user or device.name


def _optional_entity_picker(
    key: str, domain: str, current: str | None
) -> tuple[vol.Marker, selector.EntitySelector]:
    """Optional entity selector, pre-filled when a current value exists.

    Options flow submissions replace the whole options dict, so existing
    values must be pre-filled as defaults to survive a submit.
    """
    marker = vol.Optional(key, default=current) if current else vol.Optional(key)
    return marker, selector.EntitySelector(
        selector.EntitySelectorConfig(domain=domain)
    )


class EvFlowConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for EV Flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step: pick the car and price sensors."""
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_BATTERY_SENSOR])
            self._abort_if_unique_id_configured()
            self._data = user_input
            return await self.async_step_charger()

        return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA)

    async def async_step_charger(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the car's charging switch and (optionally) charge limit.

        EV Flow only sends commands to these entities while the charger
        control switch is turned on — it is off by default.
        """
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_name()

        return self.async_show_form(
            step_id="charger", data_schema=STEP_CHARGER_DATA_SCHEMA
        )

    async def async_step_name(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Name the car, pre-filled from the battery sensor's device name."""
        if user_input is not None:
            name = user_input.get(CONF_NAME) or DEFAULT_NAME
            data = {**self._data, CONF_NAME: name}
            return self.async_create_entry(title=name, data=data)

        battery_sensor = self._data[CONF_BATTERY_SENSOR]
        device_name = _device_name_for_entity(self.hass, battery_sensor)
        default = f"{device_name} chargescheduler" if device_name else DEFAULT_NAME
        schema = vol.Schema({vol.Optional(CONF_NAME, default=default): str})
        return self.async_show_form(step_id="name", data_schema=schema)

    @staticmethod
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> EvFlowOptionsFlow:
        """Get the options flow for this handler."""
        return EvFlowOptionsFlow()


class EvFlowOptionsFlow(OptionsFlow):
    """Handle EV Flow options: charging targets, charger power, car entities."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        options = {**self.config_entry.options}
        fields: dict[vol.Marker, Any] = {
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
        # Charger pickers are optional: entries created before the switch
        # platform existed can add (or change) them here. Options override
        # the config-entry data; pre-fill from either so a submit keeps them.
        for key, domain in (
            (CONF_CHARGER_SWITCH, "switch"),
            (CONF_CHARGER_LIMIT, "number"),
            (CONF_PLUG_SENSOR, "binary_sensor"),
        ):
            current = options.get(key) or self.config_entry.data.get(key)
            marker, picker = _optional_entity_picker(key, domain, current)
            fields[marker] = picker
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))
