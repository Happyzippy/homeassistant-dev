"""EV Flow — schedule-aware optimal EV charging."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall

from .const import DOMAIN

PLATFORMS = ["sensor"]


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on options change so the charge plan uses the new settings."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EV Flow from a config entry."""
    entry.async_on_unload(entry.add_update_listener(async_update_options))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def handle_backfill(call: ServiceCall) -> None:
        """Force a re-backfill of all EV Flow forecast sensors."""
        for sensor in hass.data.get(DOMAIN, {}).values():
            if hasattr(sensor, "async_backfill"):
                await sensor.async_backfill()

    if not hass.services.has_service(DOMAIN, "backfill"):
        hass.services.async_register(DOMAIN, "backfill", handle_backfill)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
