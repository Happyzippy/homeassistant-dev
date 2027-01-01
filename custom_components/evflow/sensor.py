"""Sensor platform for EV Flow — hourly usage forecast for a future scheduler."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TypedDict, cast

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BATTERY_CAPACITY_KWH,
    CONF_BATTERY_SENSOR,
    CONF_CHARGER_POWER_KW,
    CONF_FUTURE_PRICE_PREMIUM,
    CONF_MIN_SOC,
    CONF_PLANNER,
    CONF_PRICE_SENSOR,
    CONF_TARGET_SOC,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_CHARGER_POWER_KW,
    DEFAULT_FUTURE_PRICE_PREMIUM,
    DEFAULT_MIN_SOC,
    DEFAULT_PLANNER,
    DEFAULT_TARGET_SOC,
    DEPARTURE_LEAD,
    DOMAIN,
    FORECAST_SURCHARGE,
    FORECAST_VAT,
    HISTORY_BACKFILL,
    MAX_HOURLY_KWH,
    MIN_HOURLY_KWH,
    PLANNER_HEURISTIC,
    PLANNER_LP,
)
from .forecast import (
    Bucket,
    DayMax,
    DayTotal,
    backfill_from_states,
    compute_forecast,
    record_day_max,
    record_day_total,
    record_sample,
)
from .forecast import bucket_key as _bucket_key
from .forecast import daytype_key as _daytype_key  # noqa: F401  (re-export)
from .planner import PlanResult, plan_charge, plan_charge_lp, window_spans
from .schemas import ForecastAttributes, PlanAttributes, PlanWindow, WindowsAttributes

_LOGGER = logging.getLogger(__name__)


class _TestWindow(TypedDict):
    """An active test charging window overlay (runtime state, not published)."""

    start: datetime
    end: datetime
    kwh: float


class EvFlowUsageForecastSensor(SensorEntity):
    """Hourly usage forecast over a 7-day lookahead.

    Tracks the configured SOC sensor, converts hourly SOC deltas to kWh, and
    keeps per-(weekday, hour) running statistics with a 4-week half-life
    forgetting factor. State is the expected kWh for the current hour;
    attributes carry the full 168-hour forecast (avg and decayed max).

    Internal state (buckets, day totals/max) is persisted via Store to
    .storage/ rather than entity attributes, so the recorder does not log
    hundreds of bucket entries on every state write.
    """

    _attr_has_entity_name = True
    _attr_name = "Usage forecast"
    _attr_icon = "mdi:chart-line"
    _attr_native_unit_of_measurement = "kWh"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._battery_sensor = entry.data[CONF_BATTERY_SENSOR]
        self._capacity_kwh = entry.options.get(
            CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH
        )
        self._attr_unique_id = f"{entry.entry_id}_usage_forecast"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )
        self._store: Store = Store(hass, 1, f"{DOMAIN}_{entry.entry_id}")
        # bucket key -> {"s": sum, "w": weight, "M": max, "t": iso}
        self._buckets: dict[str, Bucket] = {}
        self._day_totals: dict[int, DayTotal] = {}  # weekday -> {"s","w","t"}
        self._day_max: dict[int, DayMax] = {}  # weekday -> {"M","t"}
        self._pending_kwh = 0.0
        self._day_usage_kwh = 0.0
        self._today_usage_hourly: dict[int, float] = {}  # UTC hour -> actual kWh today
        self._prev_soc: float | None = None

    async def _load_state(self) -> None:
        """Load persisted buckets and day stats from .storage/."""
        data = await self._store.async_load()
        if data is None:
            return
        self._buckets = data.get("buckets") or {}
        raw_totals = data.get("day_totals") or {}
        # Backwards/forwards compatible: plain floats or {"s","w","t"} dicts
        for k, v in raw_totals.items():
            self._day_totals[int(k)] = (
                v
                if isinstance(v, dict)
                else {"s": v, "w": 1.0, "t": dt_util.utcnow().isoformat()}
            )
        for k, v in (data.get("day_max") or {}).items():
            self._day_max[int(k)] = (
                v
                if isinstance(v, dict)
                else {"M": v, "t": dt_util.utcnow().isoformat()}
            )

    async def _save_state(self) -> None:
        """Persist buckets and day stats to .storage/."""
        await self._store.async_save(
            {
                "buckets": self._buckets,
                "day_totals": {str(k): v for k, v in self._day_totals.items()},
                "day_max": {str(k): v for k, v in self._day_max.items()},
            }
        )

    async def async_added_to_hass(self) -> None:
        """Load persisted state, backfill from history, then track SOC."""
        await self._load_state()

        state = self._hass.states.get(self._battery_sensor)
        if state is not None and state.state not in ("unknown", "unavailable"):
            self._prev_soc = float(state.state)

        # Always re-seed from history on setup: persisted buckets are only a
        # fallback if the recorder is unavailable, and _today_usage_hourly (the
        # elapsed hours' actuals) is only populated by the backfill.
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
        await self._save_state()
        self.async_write_ha_state()

    async def _backfill_from_history(self) -> None:
        """Seed buckets and today's hourly actuals from recorder history."""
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
                (s.last_updated, float(s.state))
                for s in result.get(self._battery_sensor, [])
                if s.state not in ("unknown", "unavailable")
            ),
            key=lambda x: x[0],
        )
        bf = backfill_from_states(states, dt_util.utcnow(), self._capacity_kwh)
        self._buckets = bf.buckets
        self._day_totals = bf.day_totals
        self._day_max = bf.day_max
        self._today_usage_hourly = bf.today_usage_hourly
        if bf.prev_soc is not None:
            self._prev_soc = bf.prev_soc

    @callback
    def _on_soc_change(self, event: Event) -> None:
        """Accumulate kWh drawn since the previous sample into the pending hour."""
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in ("unknown", "unavailable"):
            return
        soc = float(new_state.state)
        if self._prev_soc is not None:
            self._pending_kwh += (self._prev_soc - soc) / 100 * self._capacity_kwh
        self._prev_soc = soc

    @callback
    def _on_hour(self, now: datetime) -> None:
        """Finalize the hour into its bucket; at midnight, anchor the day total."""
        if now.tzinfo is not None:
            now = now.astimezone(UTC)
        ended = now - timedelta(hours=1)
        # Charging (negative SOC delta) is not usage: clamp like _record and
        # the backfill do, so today's actuals and the day total never go negative.
        kwh = max(MIN_HOURLY_KWH, min(MAX_HOURLY_KWH, self._pending_kwh))
        if kwh != 0.0 or self._buckets:
            self._record(_bucket_key(ended), kwh, now)
        if ended.date() == now.date():
            self._today_usage_hourly[ended.hour] = kwh
        else:
            self._today_usage_hourly.clear()
        self._day_usage_kwh += kwh
        self._pending_kwh = 0.0
        if ended.date() != now.date():  # midnight UTC crossed: close the day
            self._record_day_total(ended.weekday(), self._day_usage_kwh, now)
            self._record_day_max(ended.weekday(), self._day_usage_kwh, now)
            self._day_usage_kwh = 0.0
        self._refresh()
        self._hass.async_create_task(self._save_state())
        self.async_write_ha_state()

    def _record_day_total(self, wd: int, total_kwh: float, now: datetime) -> None:
        """Update the weekday's daily-total average with 4-week decay."""
        record_day_total(self._day_totals, wd, total_kwh, now)

    def _record_day_max(self, wd: int, total_kwh: float, now: datetime) -> None:
        """Update the weekday's worst-case daily total with 4-week decay."""
        record_day_max(self._day_max, wd, total_kwh, now)

    def _record(self, key: str, x: float, now: datetime) -> None:
        """Update one bucket with a new sample, decaying old state by age."""
        record_sample(self._buckets, key, x, now)

    def _refresh(self) -> None:
        """Compute state and forecast attributes from current buckets."""
        result = compute_forecast(
            self._buckets,
            self._day_totals,
            self._day_max,
            self._today_usage_hourly,
            dt_util.utcnow(),
        )
        self._attr_native_value = result.native_value
        forecast_attrs: ForecastAttributes = {
            "forecast_start": result.forecast_start,
            "elapsed_hours": result.elapsed_hours,
            "forecast_avg": result.forecast_avg,
            "forecast_max": result.forecast_max,
            "day_totals": result.day_totals,
            "day_max": result.day_max,
        }
        self._attr_extra_state_attributes = forecast_attrs


def _hourly_prices(state: State | None, n: int, start: datetime) -> list[float]:
    """Best-effort list of n hourly prices from the price sensor.

    Uses the price series attributes (raw_today/raw_tomorrow for actuals,
    forecast for the Carnot price forecast beyond, today/tomorrow/prices as
    fallbacks). Entries may be floats, {"value": ...} or {"hour"/"start":
    iso, "price"/"value": ...}; when timestamps are present they are
    mapped to the matching forecast hour, otherwise the series is aligned
    sequentially from start. Falls back to the current price flat.
    """
    if state is None:
        return [0.0] * n
    try:
        current = max(0.0, float(state.state))
    except (TypeError, ValueError):
        current = 0.0
    prices = [current] * n
    # Merge all available series; later (more authoritative) keys win.
    keys = ("prices", "tomorrow", "today", "forecast", "raw_tomorrow", "raw_today")
    # EDS publishes hourly grid tariffs separately; the Carnot `forecast`
    # series is spot-only, so add the tariff for forecast entries.
    tariffs = state.attributes.get("tariffs")
    hourly_tariff = tariffs.get("tariffs", {}) if isinstance(tariffs, dict) else {}
    by_hour: dict[datetime, float] = {}
    seq: list[float] = []
    any_series = False
    for key in keys:
        series = state.attributes.get(key)
        if not (isinstance(series, list) and series):
            continue
        any_series = True
        for item in series:
            if isinstance(item, dict):
                v = item.get("price", item.get("value"))
                h = item.get("hour", item.get("start"))
            else:
                v, h = item, None
            try:
                v = max(0.0, float(v))  # effective price is never negative
            except (TypeError, ValueError):
                continue
            if key == "forecast" and h is not None:
                # Carnot forecast is raw spot: EDS raw prices are spot+VAT,
                # and tariffs.tariffs already includes VAT, so add VAT on the
                # spot part plus the tariff and the fixed surcharge.
                local_hour = int(str(h)[11:13])  # tariff keys are local hour-of-day
                v = (
                    v * (1 + FORECAST_VAT)
                    + float(hourly_tariff.get(str(local_hour), 0.0))
                    + FORECAST_SURCHARGE
                )
            seq.append(v)
            if h is not None:
                try:
                    by_hour[datetime.fromisoformat(str(h)).astimezone(UTC)] = v
                except ValueError:
                    pass
    if any_series and by_hour:
        for i in range(n):
            t = (start + timedelta(hours=i)).replace(
                minute=0, second=0, microsecond=0, tzinfo=UTC
            )
            if t in by_hour:
                prices[i] = by_hour[t]
    else:
        for i in range(min(n, len(seq))):
            prices[i] = seq[i]
    return prices


class EvFlowChargeWindowsSensor(SensorEntity):
    """Charge windows derived from the usage forecast.

    The only runtime caller of window_spans(): every UTC calendar day gets a
    window from arrival home to the day's first departure. State is the ISO
    time of the next window's start (or "none"); attributes carry the window
    spans as {"start", "end"} ISO pairs plus next_window_start. The charge
    plan sensor consumes these attributes (via the state machine) as its
    planning input.
    """

    _attr_has_entity_name = True
    _attr_name = "Charge windows"
    _attr_icon = "mdi:clock-outline"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        forecast_sensor: EvFlowUsageForecastSensor,
    ) -> None:
        self._hass = hass
        self._forecast_sensor = forecast_sensor
        self._attr_unique_id = f"{entry.entry_id}_charge_windows"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )

    async def async_added_to_hass(self) -> None:
        """Recompute windows on forecast changes and every hour."""
        self.async_on_remove(
            async_track_state_change_event(
                self._hass,
                [self._forecast_sensor.entity_id],
                self._on_change,
            )
        )
        self.async_on_remove(
            async_track_time_change(self._hass, self._on_change, minute=0, second=0)
        )
        self._recalc()

    @callback
    def _on_change(self, event_or_now: Event | datetime) -> None:
        """Recompute the windows."""
        self._recalc()
        self.async_write_ha_state()

    def _recalc(self) -> None:
        """Compute window spans from the current forecast."""
        state = self._hass.states.get(self._forecast_sensor.entity_id)
        attrs = cast(ForecastAttributes, state.attributes) if state is not None else {}
        forecast_avg = attrs.get("forecast_avg") or []
        if not forecast_avg:
            self._attr_native_value = "none"
            self._attr_extra_state_attributes = cast(
                WindowsAttributes,
                {
                    "forecast_start": None,
                    "windows": [],
                    "next_window_start": None,
                },
            )
            return
        start = datetime.fromisoformat(attrs["forecast_start"])
        elapsed = attrs.get("elapsed_hours", 0)
        spans = window_spans(start, forecast_avg, elapsed)
        windows = [
            {
                "start": (start + timedelta(hours=w0)).isoformat(),
                "end": (start + timedelta(hours=w1)).isoformat(),
            }
            for w0, w1 in spans
        ]
        next_start = windows[0]["start"] if windows else None
        self._attr_native_value = next_start or "none"
        windows_attrs: WindowsAttributes = {
            "forecast_start": attrs["forecast_start"],
            "windows": windows,
            "next_window_start": next_start,
        }
        self._attr_extra_state_attributes = windows_attrs


class EvFlowChargePlanSensor(SensorEntity):
    """Advisory charge plan derived from the usage forecast, charge windows,
    and prices.

    State is the ISO time of the next planned charge start (or "none").
    Attributes carry the 168-hour charge_plan (kWh/h) and the charge
    windows with their deadlines. Windows are an input here: the sensor
    reads them from the charge-windows sensor's state-machine attributes
    and never detects them itself.
    """

    _attr_has_entity_name = True
    _attr_name = "Charge plan"
    _attr_icon = "mdi:ev-station"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        forecast_sensor: EvFlowUsageForecastSensor,
        windows_sensor: EvFlowChargeWindowsSensor,
    ) -> None:
        self._hass = hass
        self._forecast_sensor = forecast_sensor
        self._windows_sensor = windows_sensor
        self._battery_sensor = entry.data[CONF_BATTERY_SENSOR]
        self._price_sensor = entry.data[CONF_PRICE_SENSOR]
        self._attr_unique_id = f"{entry.entry_id}_charge_plan"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )
        opts = entry.options
        self._target_soc = opts.get(CONF_TARGET_SOC, DEFAULT_TARGET_SOC)
        self._min_soc = opts.get(CONF_MIN_SOC, DEFAULT_MIN_SOC)
        self._charger_kw = opts.get(CONF_CHARGER_POWER_KW, DEFAULT_CHARGER_POWER_KW)
        self._capacity_kwh = opts.get(
            CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH
        )
        self._price_premium = opts.get(
            CONF_FUTURE_PRICE_PREMIUM, DEFAULT_FUTURE_PRICE_PREMIUM
        )
        self._planner = opts.get(CONF_PLANNER, DEFAULT_PLANNER)
        # Active test charging window overlay (evflow.test_charge service).
        self._test_window: _TestWindow | None = None
        self._test_window_cancel: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Recalculate on SOC/price/forecast changes and every hour."""
        if self._planner == PLANNER_LP:
            # plan_charge_lp imports scipy lazily; do that import off the
            # event loop so HA does not flag blocking calls in the loop
            await self._hass.async_add_executor_job(
                lambda: __import__("scipy.optimize", fromlist=["linprog"])
            )
        self.async_on_remove(
            async_track_state_change_event(
                self._hass,
                [
                    self._battery_sensor,
                    self._price_sensor,
                    self._forecast_sensor.entity_id,
                    self._windows_sensor.entity_id,
                ],
                self._on_change,
            )
        )
        self.async_on_remove(
            async_track_time_change(self._hass, self._on_change, minute=0, second=0)
        )
        self._recalc()

    @callback
    def _on_change(self, event_or_now: Event | datetime) -> None:
        """Recompute the plan."""
        self._recalc()
        self.async_write_ha_state()

    @callback
    def start_test_window(self, kwh: float, duration_minutes: float) -> None:
        """Inject a temporary test charging window into the published plan.

        The overlay is merged into every recalculation until the window
        expires, so the charger control switch reads a normal "charge now"
        plan and executes the session through its regular gated path.
        Called by the evflow.test_charge service.
        """
        now = dt_util.utcnow()
        end = now + timedelta(minutes=duration_minutes)
        if self._test_window_cancel is not None:
            self._test_window_cancel()
            self._test_window_cancel = None
        self._test_window = {"start": now, "end": end, "kwh": kwh}
        self._test_window_cancel = async_track_point_in_time(
            self._hass, self._on_test_window_expired, end
        )
        self._recalc()
        self.async_write_ha_state()

    @callback
    def _on_test_window_expired(self, now: datetime) -> None:
        """Drop the expired test window and republish the plain plan."""
        self._test_window = None
        self._test_window_cancel = None
        self._recalc()
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the test-window expiry timer when the entity is removed."""
        if self._test_window_cancel is not None:
            self._test_window_cancel()
            self._test_window_cancel = None
        await super().async_will_remove_from_hass()

    def _apply_test_window(self, attrs: PlanAttributes, now: datetime) -> None:
        """Merge an active test window into the plan attributes being published.

        Raises the covered hours' planned kWh to at least the test energy (so
        the plan reads "charge now") and appends the window to the windows
        list. The overlay survives recalculations until the window expires.
        """
        tw = self._test_window
        if tw is None or now >= tw["end"]:
            return
        start = tw["start"]
        end = tw["end"]
        kwh = tw["kwh"]
        charge_plan = attrs.get("charge_plan") or []
        if not attrs.get("forecast_start") or not charge_plan:
            # No forecast yet: synthesize a minimal plan around the window so
            # the plan still reads as valid for the charger control switch.
            fs = start.replace(minute=0, second=0, microsecond=0)
            hours = int((end - fs).total_seconds() // 3600) + 1
            attrs["forecast_start"] = fs.isoformat()
            charge_plan = [0.0] * hours
            attrs["soc_projection"] = []
        fs = datetime.fromisoformat(str(attrs["forecast_start"]))
        first = max(0, int((start - fs).total_seconds() // 3600))
        last = min(len(charge_plan) - 1, int((end - fs).total_seconds() // 3600))
        for i in range(first, last + 1):
            charge_plan[i] = max(float(charge_plan[i]), kwh)
        attrs["charge_plan"] = charge_plan
        window: PlanWindow = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "kwh": kwh,
            "test": True,
        }
        attrs["windows"] = [*(attrs.get("windows") or []), window]
        next_start = attrs.get("next_charge_start")
        if next_start is None:
            attrs["next_charge_start"] = start.isoformat()
        else:
            try:
                earlier = start < datetime.fromisoformat(next_start)
            except ValueError:
                earlier = True
            if earlier:
                attrs["next_charge_start"] = start.isoformat()

    def _window_spans(self, start: datetime) -> list[tuple[int, int]]:
        """Window hour spans from the charge-windows sensor's attributes.

        The plan never detects windows itself: it parses the {start, end} ISO
        pairs back into (w0, w1) hour indices relative to the forecast start.
        """
        wstate = self._hass.states.get(self._windows_sensor.entity_id)
        wattrs = (
            cast(WindowsAttributes, wstate.attributes) if wstate is not None else {}
        )
        spans: list[tuple[int, int]] = []
        for w in wattrs.get("windows") or []:
            w0 = int(
                (datetime.fromisoformat(w["start"]) - start).total_seconds() // 3600
            )
            w1 = int(
                (datetime.fromisoformat(w["end"]) - start).total_seconds() // 3600
            )
            spans.append((w0, w1))
        return spans

    def _recalc(self) -> None:
        """Run the planner over the current forecast, windows, prices, and SOC."""
        now = dt_util.utcnow()
        fstate = self._hass.states.get(self._forecast_sensor.entity_id)
        attrs = (
            cast(ForecastAttributes, fstate.attributes) if fstate is not None else {}
        )
        forecast_avg = attrs.get("forecast_avg") or []
        day_max_raw = attrs.get("day_max") or {}
        if not forecast_avg:
            plan_attrs = cast(
                PlanAttributes,
                {
                    "forecast_start": None,
                    "charge_plan": [],
                    "windows": [],
                    "next_charge_start": None,
                },
            )
            self._apply_test_window(plan_attrs, now)
            self._attr_native_value = plan_attrs.get("next_charge_start") or "none"
            self._attr_extra_state_attributes = plan_attrs
            return
        day_max = {int(k): float(v) for k, v in day_max_raw.items()}
        start = datetime.fromisoformat(attrs["forecast_start"])
        spans = self._window_spans(start)
        price_state = self._hass.states.get(self._price_sensor)
        prices = (
            _hourly_prices(price_state, len(forecast_avg), start)
            if price_state is not None
            else [0.0] * len(forecast_avg)
        )
        # Add the additive future premium with age first (low future prices
        # are the least trustworthy), then clamp at 0: a negative raw price
        # plus a small premium still lands at 0.
        prices = [
            max(0.0, p + self._price_premium * (i / 24.0)) for i, p in enumerate(prices)
        ]
        soc_state = self._hass.states.get(self._battery_sensor)
        try:
            soc = float(soc_state.state) if soc_state is not None else self._min_soc
        except (TypeError, ValueError):
            soc = self._min_soc
        elapsed = attrs.get("elapsed_hours", 0)
        plan: PlanResult | None = None
        planner_used = PLANNER_HEURISTIC if self._planner != PLANNER_LP else PLANNER_LP
        if self._planner == PLANNER_LP:
            # LP constrained to the charge windows from the charge-windows
            # sensor (scipy is a manifest requirement; imported lazily in
            # plan_charge_lp). If the window constraint makes it infeasible,
            # fall back to the heuristic plan rather than failing the sensor.
            try:
                plan = plan_charge_lp(
                    start,
                    forecast_avg,
                    prices,
                    soc,
                    self._min_soc,
                    self._charger_kw,
                    self._capacity_kwh,
                    0.25,
                    self._target_soc,
                    day_max,
                    elapsed,
                    win_spans=spans,
                )
            except RuntimeError:
                _LOGGER.warning("LP planner infeasible; falling back to heuristic")
                plan = None
                planner_used = PLANNER_HEURISTIC
            else:
                # The LP charges only inside the windows, so report those as
                # the windows (same shape as the heuristic planner's windows).
                plan["windows"] = [
                    {
                        "start": (start + timedelta(hours=w0)).isoformat(),
                        "end": (
                            start + timedelta(hours=w1) - DEPARTURE_LEAD
                        ).isoformat(),
                        "kwh": round(
                            sum(plan["charge_plan"][w0 : min(w1, len(forecast_avg))]), 2
                        ),
                    }
                    for w0, w1 in spans
                ]
        if plan is None:
            plan = plan_charge(
                start,
                forecast_avg,
                day_max,
                prices,
                soc,
                self._target_soc,
                self._min_soc,
                self._charger_kw,
                self._capacity_kwh,
                spans,
                elapsed=elapsed,
            )
        plan_attrs: PlanAttributes = {
            "forecast_start": attrs["forecast_start"],
            "charge_plan": plan["charge_plan"],
            "soc_projection": plan["soc_projection"],
            "windows": plan["windows"],
            "next_charge_start": plan["next_charge_start"],
            "target_soc": self._target_soc,
            "min_soc": self._min_soc,
            "charger_power_kw": self._charger_kw,
            "planner": planner_used,
        }
        self._apply_test_window(plan_attrs, now)
        self._attr_native_value = plan_attrs.get("next_charge_start") or "none"
        self._attr_extra_state_attributes = plan_attrs


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the EV Flow forecast, charge-windows, and charge-plan sensors."""
    sensor = EvFlowUsageForecastSensor(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = sensor
    windows_sensor = EvFlowChargeWindowsSensor(hass, entry, sensor)
    hass.data[DOMAIN][f"{entry.entry_id}_windows"] = windows_sensor
    plan_sensor = EvFlowChargePlanSensor(hass, entry, sensor, windows_sensor)
    hass.data[DOMAIN][f"{entry.entry_id}_plan"] = plan_sensor
    async_add_entities([sensor, windows_sensor, plan_sensor])
