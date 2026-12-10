"""Sensor platform for EV Flow — hourly usage forecast for a future scheduler."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    BACKFILL_BLEND,
    BATTERY_CAPACITY_KWH,
    CONF_BATTERY_SENSOR,
    DOMAIN,
    FORECAST_HOURS,
    HISTORY_BACKFILL,
    LAMBDA_PER_WEEK,
    MAX_HOURLY_KWH,
    MIN_HOURLY_KWH,
)

_LOGGER = logging.getLogger(__name__)


def _bucket_key(t: datetime) -> str:
    """Specific bucket for the hour containing t: '<weekday>-<hour>' in UTC."""
    if t.tzinfo is not None:
        t = t.astimezone(UTC)
    return f"{t.weekday()}-{t.hour}"


def _daytype_key(t: datetime) -> str:
    """Day-type bucket for the hour containing t: 'w-<hour>' or 'e-<hour>'."""
    if t.tzinfo is not None:
        t = t.astimezone(UTC)
    return f"{'e' if t.weekday() >= 5 else 'w'}-{t.hour}"


class EvFlowUsageForecastSensor(SensorEntity, RestoreEntity):
    """Hourly usage forecast over a 7-day lookahead.

    Tracks the configured SOC sensor, converts hourly SOC deltas to kWh, and
    keeps per-(weekday, hour) running statistics with a 4-week half-life
    forgetting factor. State is the expected kWh for the current hour;
    attributes carry the full 168-hour forecast (avg and decayed max).
    """

    _attr_has_entity_name = True
    _attr_name = "Usage forecast"
    _attr_icon = "mdi:chart-line"
    _attr_native_unit_of_measurement = "kWh"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._battery_sensor = entry.data[CONF_BATTERY_SENSOR]
        self._attr_unique_id = f"{entry.entry_id}_usage_forecast"
        # bucket key -> {"s": sum, "w": weight, "M": max, "t": iso}
        self._buckets: dict[str, dict] = {}
        self._pending_kwh = 0.0
        self._prev_soc: float | None = None

    async def async_added_to_hass(self) -> None:
        """Restore buckets, backfill from history if empty, then track SOC."""
        last = await self.async_get_last_state()
        if last is not None:
            for key, b in (last.attributes.get("buckets") or {}).items():
                self._buckets[key] = b

        state = self._hass.states.get(self._battery_sensor)
        if state is not None and state.state not in ("unknown", "unavailable"):
            self._prev_soc = float(state.state)

        if not self._buckets:
            await self._backfill_from_history()

        self.async_on_remove(
            async_track_state_change_event(
                self._hass, [self._battery_sensor], self._on_soc_change
            )
        )
        self.async_on_remove(
            async_track_time_change(self._hass, self._on_hour, minute=0, second=0)
        )
        self._refresh()

    async def async_backfill(self) -> None:
        """Force a re-seed: clear buckets and backfill from history."""
        self._buckets.clear()
        await self._backfill_from_history()
        self._refresh()
        self.async_write_ha_state()

    async def _backfill_from_history(self) -> None:
        """Seed buckets from recorder history of the battery sensor."""
        from homeassistant.components.recorder.history import (
            state_changes_during_period,
        )

        start = dt_util.utcnow() - HISTORY_BACKFILL
        try:
            result = await self._hass.async_add_executor_job(
                state_changes_during_period,
                self._hass,
                start,
                None,
                self._battery_sensor,
            )
        except Exception as err:  # recorder not running / no history
            _LOGGER.warning("Backfill failed for %s: %s", self._battery_sensor, err)
            return
        states = sorted(
            (
                s
                for s in result.get(self._battery_sensor, [])
                if s.state not in ("unknown", "unavailable")
            ),
            key=lambda s: s.last_updated,
        )
        # Aggregate SOC deltas per hour first: one sample per hour, so
        # avg/max reflect true hourly usage, not individual SOC steps.
        hourly: dict[datetime, float] = {}
        prev: float | None = None
        for s in states:
            soc = float(s.state)
            if prev is not None:
                t = s.last_updated.replace(minute=0, second=0, microsecond=0)
                kwh = (prev - soc) / 100 * BATTERY_CAPACITY_KWH
                kwh = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, kwh))
                hourly[t] = hourly.get(t, 0.0) + kwh
            prev = soc
        # Collect the two bucket sets, then blend each (weekday, hour) sample
        # with the day-type hourly profile using a constant weight.
        specific: dict[str, list[float]] = {}
        daytype: dict[str, list[float]] = {}
        latest: dict[str, datetime] = {}
        for t, kwh in hourly.items():
            specific.setdefault(_bucket_key(t), []).append(kwh)
            daytype.setdefault(_daytype_key(t), []).append(kwh)
            latest[_bucket_key(t)] = t
        # Write every (weekday, hour) bucket: blend the specific day profile
        # with the day-type hourly profile where both exist; where only the
        # day-type profile has data, bleed it to all weekdays of that type.
        for wd in range(7):
            for h in range(24):
                k1 = f"{wd}-{h}"
                k2 = f"{'e' if wd >= 5 else 'w'}-{h}"
                dt_vals = daytype.get(k2, [])
                if not dt_vals:
                    continue
                dt_avg = sum(dt_vals) / len(dt_vals)
                vals = specific.get(k1)
                if vals:
                    spec_avg = sum(vals) / len(vals)
                    blended = BACKFILL_BLEND * spec_avg + (1 - BACKFILL_BLEND) * dt_avg
                    m = max(max(vals), max(dt_vals))
                    w = float(len(vals))
                    t = latest[k1]
                else:
                    blended = dt_avg
                    m = max(dt_vals)
                    w = 0.5  # day-type-only evidence, lighter weight
                    t = dt_util.utcnow()
                blended = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, blended))
                self._buckets[k1] = {
                    "s": blended * w,
                    "w": w,
                    "M": max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, m)),
                    "t": t.isoformat(),
                }
        if states:
            self._prev_soc = float(states[-1].state)

    @callback
    def _on_soc_change(self, event: Event) -> None:
        """Accumulate kWh drawn since the previous sample into the pending hour."""
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in ("unknown", "unavailable"):
            return
        soc = float(new_state.state)
        if self._prev_soc is not None:
            self._pending_kwh += (self._prev_soc - soc) / 100 * BATTERY_CAPACITY_KWH
        self._prev_soc = soc

    @callback
    def _on_hour(self, now: datetime) -> None:
        """Finalize the hour that just ended into its bucket."""
        ended = now - timedelta(hours=1)
        if self._pending_kwh != 0.0 or self._buckets:
            self._record(_bucket_key(ended), self._pending_kwh, now)
        self._pending_kwh = 0.0
        self._refresh()
        self.async_write_ha_state()

    def _record(self, key: str, x: float, now: datetime) -> None:
        """Update one bucket with a new sample, decaying old state by age."""
        x = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, x))
        b = self._buckets.get(key)
        if b is None:
            self._buckets[key] = {"s": x, "w": 1.0, "M": x, "t": now.isoformat()}
            return
        age_weeks = (now - datetime.fromisoformat(b["t"])).total_seconds() / (7 * 86400)
        decay = LAMBDA_PER_WEEK**age_weeks
        b["s"] = b["s"] * decay + x
        b["w"] = b["w"] * decay + 1.0
        b["M"] = max(b["M"] * decay, x)
        b["t"] = now.isoformat()

    def _refresh(self) -> None:
        """Compute state and forecast attributes from current buckets."""
        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        avg: list[float] = []
        mx: list[float] = []
        for i in range(FORECAST_HOURS):
            t = start + timedelta(hours=i)
            b = self._buckets.get(_bucket_key(t))
            if b and b["w"] > 0:
                avg.append(round(b["s"] / b["w"], 2))
                mx.append(round(b["M"], 2))
            else:
                avg.append(0.0)
                mx.append(0.0)
        current = self._buckets.get(_bucket_key(start))
        self._attr_native_value = (
            round(current["s"] / current["w"], 2)
            if current and current["w"] > 0
            else 0.0
        )
        self._attr_extra_state_attributes = {
            "forecast_start": start.isoformat(),
            "forecast_avg": avg,
            "forecast_max": mx,
            "buckets": self._buckets,
        }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the EV Flow usage forecast sensor."""
    sensor = EvFlowUsageForecastSensor(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = sensor
    async_add_entities([sensor])
