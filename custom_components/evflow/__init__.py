"""EV Flow — schedule-aware optimal EV charging."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall

from .const import CHARGE_THRESHOLD_KWH, DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "switch"]


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on options change so the charge plan uses the new settings."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EV Flow from a config entry."""
    entry.async_on_unload(entry.add_update_listener(async_update_options))
    # Forwarded sequentially on purpose: the switch platform reads the
    # charge-plan sensor that the sensor platform sets up.
    for platform in PLATFORMS:
        await hass.config_entries.async_forward_entry_setups(entry, [platform])

    async def handle_backfill(call: ServiceCall) -> None:
        """Force a re-backfill of all EV Flow forecast sensors."""
        for sensor in hass.data.get(DOMAIN, {}).values():
            if hasattr(sensor, "async_backfill"):
                await sensor.async_backfill()

    async def handle_clear_override(call: ServiceCall) -> None:
        """Clear manual overrides, optionally only for targeted switches."""
        from .switch import EvFlowChargerControlSwitch

        target_ids = call.data.get("entity_id")
        if isinstance(target_ids, str):
            target_ids = [target_ids]
        for obj in hass.data.get(DOMAIN, {}).values():
            if not isinstance(obj, EvFlowChargerControlSwitch):
                continue
            if target_ids and obj.entity_id not in target_ids:
                continue
            obj.clear_override_manual()

    async def handle_test_charge(call: ServiceCall) -> None:
        """Inject a temporary test charging window into the charge plan.

        The window starts now and lasts ``duration_minutes``; the charger
        control switch executes it through its normal gated path (control
        switch on, plug sensor, command cooldown) and the plan reverts when
        the window expires.
        """
        from .sensor import EvFlowChargePlanSensor

        try:
            kwh = float(call.data.get("kwh", 1.0))
            duration = float(call.data.get("duration_minutes", 10))
        except (TypeError, ValueError) as err:
            raise ValueError(f"Invalid test_charge parameters: {err}") from err
        if kwh <= 0 or duration <= 0:
            raise ValueError("kwh and duration_minutes must be positive")
        if kwh < CHARGE_THRESHOLD_KWH:
            _LOGGER.warning(
                "test_charge kwh=%s is below the %.1f kWh charge threshold; "
                "the window will not trigger a charging start",
                kwh,
                CHARGE_THRESHOLD_KWH,
            )
        target_ids = call.data.get("entity_id")
        if isinstance(target_ids, str):
            target_ids = [target_ids]
        for obj in hass.data.get(DOMAIN, {}).values():
            if not isinstance(obj, EvFlowChargePlanSensor):
                continue
            if target_ids and obj.entity_id not in target_ids:
                continue
            obj.start_test_window(kwh, duration)

    if not hass.services.has_service(DOMAIN, "backfill"):
        hass.services.async_register(DOMAIN, "backfill", handle_backfill)
    if not hass.services.has_service(DOMAIN, "clear_override"):
        hass.services.async_register(DOMAIN, "clear_override", handle_clear_override)
    if not hass.services.has_service(DOMAIN, "test_charge"):
        hass.services.async_register(DOMAIN, "test_charge", handle_test_charge)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    data = hass.data.get(DOMAIN, {})
    prefix = f"{entry.entry_id}_"
    for key in [k for k in data if k == entry.entry_id or k.startswith(prefix)]:
        data.pop(key, None)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
