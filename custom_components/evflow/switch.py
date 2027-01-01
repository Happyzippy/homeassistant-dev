"""Switch platform for EV Flow — executes the charge plan against the car.

The charger control switch is the single opt-in point between EV Flow's
advisory charge plan and the vehicle. It is OFF by default: until the user
turns it on, EV Flow never sends a command to the car.

Design constraints (docs/car-integration-spec.md):
- Polling is free, pushing is expensive: every car command wakes the
  vehicle, so commands are rare, cooldown-gated, and never queued.
- One wake-up per session: the charge limit and the start command are sent
  together when a session begins.
- The car finishes natively at its charge limit; EV Flow only intervenes
  when the plan genuinely changes.
- Manual changes to the car win: EV Flow yields (override mode) instead of
  fighting the user.
- Start commands are gated on an optional plug sensor: no confirmed cable,
  no start (and no wasted wake-up).

The switch is fully event-driven: it reacts to state changes of the car's
charging switch, the car's charge limit, and EV Flow's own charge-plan
sensor. It runs no polling timer of its own.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CHARGE_THRESHOLD_KWH,
    CONF_BATTERY_SENSOR,
    CONF_CHARGER_LIMIT,
    CONF_CHARGER_SWITCH,
    CONF_PLUG_SENSOR,
    CONF_TARGET_SOC,
    DEFAULT_TARGET_SOC,
    DOMAIN,
    MIN_COMMAND_INTERVAL,
    NATIVE_FINISH_TOLERANCE_PCT,
    OVERRIDE_TIMEOUT,
    STOP_HYSTERESIS_COUNT,
)

_LOGGER = logging.getLogger(__name__)

UNAVAILABLE_STATES = ("unknown", "unavailable")


def _configured_entity(entry: ConfigEntry, key: str) -> str | None:
    """Entity id for a config entry key: options override the data.

    Entries created before the pickers existed carry the entities in data;
    entries configured (or updated) via the options flow carry them in
    options.
    """
    return entry.options.get(key) or entry.data.get(key)


class EvFlowChargerControlSwitch(SwitchEntity, RestoreEntity):
    """Execute the EV Flow charge plan against the car's charging switch.

    The entity state is the CONTROL state (on = EV Flow may send commands
    to the car), not the car's charging state — the car's actual state is
    mirrored in the ``car_charging`` attribute. Control defaults to off so
    a car never charges unless the user explicitly enables it; the previous
    state is restored across restarts.
    """

    _attr_has_entity_name = True
    _attr_name = "Charger control"
    _attr_icon = "mdi:car-electric"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the charger control switch from a config entry."""
        self._hass = hass
        self._entry = entry
        # async_setup_entry guarantees a charger switch is configured.
        self._charger_switch = _configured_entity(entry, CONF_CHARGER_SWITCH)
        self._charger_limit = _configured_entity(entry, CONF_CHARGER_LIMIT)
        self._plug_sensor = _configured_entity(entry, CONF_PLUG_SENSOR)
        self._battery_sensor = entry.data[CONF_BATTERY_SENSOR]
        self._target_soc = entry.options.get(CONF_TARGET_SOC, DEFAULT_TARGET_SOC)
        self._attr_unique_id = f"{entry.entry_id}_charger_control"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )

        self._control_enabled = False
        self._car_on: bool | None = None
        # Last car state EV Flow commanded (None = never commanded).
        self._commanded_state: bool | None = None
        # Whether the car has confirmed the last commanded state (matched it
        # in a poll). False means the command may have been rejected.
        self._command_confirmed: bool = True
        # Set when the car reverted a command without ever confirming it.
        self._last_command_rejected: datetime | None = None
        # Last charge limit value EV Flow pushed (None = never pushed).
        self._expected_limit: float | None = None
        # Set when the limit was changed outside EV Flow's own commands.
        self._limit_manual = False
        self._session_active = False
        self._override_active = False
        self._override_reason: str | None = None
        self._override_since: datetime | None = None
        self._stop_hysteresis = 0
        self._last_command_time: datetime | None = None
        self._was_in_window = False
        self._planned_kwh = 0.0
        self._next_charge_start: str | None = None
        self._plan_entity_id: str | None = None
        self._plan_subscribed = False

    @property
    def is_on(self) -> bool:
        """True when EV Flow charging control is enabled."""
        return self._control_enabled

    async def async_added_to_hass(self) -> None:
        """Restore the control state and subscribe to car + plan entities."""
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._control_enabled = last_state.state == "on"

        # Initial observation: the car's current state and limit are accepted
        # as-is; no override is triggered by what the car was already doing.
        self._car_on = self._read_car_on()
        self._expected_limit = self._read_limit()

        tracked = [self._charger_switch]
        if self._charger_limit:
            tracked.append(self._charger_limit)
        if self._plug_sensor:
            tracked.append(self._plug_sensor)
        self.async_on_remove(
            async_track_state_change_event(
                self._hass, tracked, self._on_tracked_event
            )
        )
        self._subscribe_plan()
        if self._control_enabled:
            # Control was on before the restart: resume plan execution.
            self._evaluate(dt_util.utcnow())
        else:
            self._update_attrs()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable charging control: EV Flow may now command the car."""
        self._control_enabled = True
        # Accept the car's current state as the baseline: enabling control
        # never fights whatever the car is already doing.
        self._commanded_state = self._read_car_on()
        self._command_confirmed = True
        self._car_on = self._commanded_state
        self._clear_override()
        self._stop_hysteresis = 0
        self._evaluate(dt_util.utcnow())
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable charging control: no more commands are sent to the car.

        The car keeps doing whatever it is currently doing (e.g. finishes
        its session natively at its charge limit); EV Flow disengages.
        """
        self._control_enabled = False
        self._session_active = False
        self._stop_hysteresis = 0
        self._clear_override()
        self._update_attrs()
        self.async_write_ha_state()

    @callback
    def clear_override_manual(self) -> None:
        """Clear the override and the manual limit flag (service call).

        This is the user's explicit "resume full control" action: unlike
        the automatic clearing conditions it also resets the manual
        charge-limit flag, so the target SoC is pushed again at the next
        session start. The currently observed limit becomes the new
        baseline so the persistent deviation does not immediately re-flag.
        """
        self._clear_override()
        self._limit_manual = False
        limit = self._read_limit()
        if limit is not None:
            self._expected_limit = limit
        self._stop_hysteresis = 0
        self._evaluate(dt_util.utcnow())
        self.async_write_ha_state()

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------

    @callback
    def _on_tracked_event(self, event: Event) -> None:
        """Re-evaluate plan vs. car state on any tracked state change."""
        self._subscribe_plan()  # in case the plan sensor appeared late
        self._evaluate(dt_util.utcnow())
        self.async_write_ha_state()

    def _subscribe_plan(self) -> None:
        """Subscribe to the charge-plan sensor once its entity id is known."""
        if self._plan_subscribed:
            return
        entity_id = self._resolve_plan_entity_id()
        if entity_id is None:
            return
        self.async_on_remove(
            async_track_state_change_event(
                self._hass, [entity_id], self._on_tracked_event
            )
        )
        self._plan_subscribed = True

    def _resolve_plan_entity_id(self) -> str | None:
        """Find the charge-plan sensor's entity id via the entity registry."""
        if self._plan_entity_id:
            return self._plan_entity_id
        entity_id = er.async_get(self._hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self._entry.entry_id}_charge_plan"
        )
        if entity_id:
            self._plan_entity_id = entity_id
        return entity_id

    # ------------------------------------------------------------------
    # State readers (polling the state machine is free)
    # ------------------------------------------------------------------

    def _read_car_on(self) -> bool | None:
        """Current car charging state; None when unknown/unavailable."""
        state = self._hass.states.get(self._charger_switch)
        if state is None or state.state in UNAVAILABLE_STATES:
            return None
        return state.state == "on"

    def _read_limit(self) -> float | None:
        """Current charge limit from the car's number entity, if configured."""
        if not self._charger_limit:
            return None
        state = self._hass.states.get(self._charger_limit)
        if state is None:
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _read_battery_soc(self) -> float | None:
        """Current battery SoC from the configured battery sensor."""
        state = self._hass.states.get(self._battery_sensor)
        if state is None:
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _read_plugged_in(self) -> bool | None:
        """Plug sensor reading; None when unconfigured or unreadable."""
        if not self._plug_sensor:
            return None
        state = self._hass.states.get(self._plug_sensor)
        if state is None or state.state in UNAVAILABLE_STATES:
            return None
        return state.state == "on"

    def _plug_blocks_start(self) -> bool:
        """True when a plug sensor is configured and does not read "on".

        Unknown/unavailable readings block too: when in doubt, don't wake
        the car. Without a plug sensor the gate is disabled.
        """
        return bool(self._plug_sensor) and self._read_plugged_in() is not True

    def _read_plan(
        self, now: datetime
    ) -> tuple[float, bool, bool, str | None, bool]:
        """Read the charge-plan sensor through the state machine.

        Returns (planned_kwh_this_hour, charge_now, in_window, next_start,
        valid). Valid is False when the plan sensor is missing, unavailable,
        or has not published a plan yet — in that case EV Flow stays hands
        off rather than treating "no plan" as "no charge".
        """
        entity_id = self._resolve_plan_entity_id()
        state = self._hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in UNAVAILABLE_STATES:
            return 0.0, False, False, None, False
        attrs = state.attributes
        forecast_start = attrs.get("forecast_start")
        charge_plan = attrs.get("charge_plan") or []
        if not forecast_start or not charge_plan:
            return 0.0, False, False, None, False

        planned = 0.0
        try:
            start = datetime.fromisoformat(forecast_start)
            idx = int((now - start).total_seconds() // 3600)
            idx = max(0, min(idx, len(charge_plan) - 1))
            planned = float(charge_plan[idx])
        except (TypeError, ValueError):
            planned = 0.0
        charge_now = planned >= CHARGE_THRESHOLD_KWH

        in_window = False
        for window in attrs.get("windows") or []:
            try:
                w_start = datetime.fromisoformat(window["start"])
                w_end = datetime.fromisoformat(window["end"])
                if w_start <= now < w_end:
                    in_window = True
                    break
            except (KeyError, TypeError, ValueError):
                continue

        next_start = attrs.get("next_charge_start")
        if next_start is None and state.state not in (*UNAVAILABLE_STATES, "none"):
            next_start = state.state
        return planned, charge_now, in_window, next_start, True

    # ------------------------------------------------------------------
    # Evaluation
    # ------------------------------------------------------------------

    @callback
    def _evaluate(self, now: datetime) -> None:
        """Compare plan vs. car state and act on mismatches.

        Called from state change events and the control switch itself.
        Never sends a command while control is off, while an override is
        active, when the plan or car state is unknown, or inside the
        command cooldown.
        """
        try:
            self._evaluate_inner(now)
        finally:
            self._update_attrs()

    def _evaluate_inner(self, now: datetime) -> None:
        """The evaluation logic; attributes are updated by the caller."""
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        planned, charge_now, in_window, next_start, plan_valid = self._read_plan(now)
        self._planned_kwh = planned
        self._next_charge_start = next_start
        car_on = self._read_car_on()
        self._car_on = car_on
        window_boundary = in_window and not self._was_in_window
        self._was_in_window = in_window

        # A charge limit changed outside EV Flow's own commands is respected:
        # the target SoC is no longer pushed at session start. Detection is
        # gated on the command cooldown: after EV Flow pushes a limit the
        # entity still reads the old value until the next coordinator poll,
        # and that lag is not a manual change.
        limit = self._read_limit()
        if (
            limit is not None
            and self._expected_limit is not None
            and limit != self._expected_limit
            and not self._limit_manual
            and self._cooldown_passed(now)
        ):
            self._limit_manual = True
            _LOGGER.info(
                "Charge limit on %s changed manually to %s; EV Flow will not "
                "overwrite it",
                self._charger_limit,
                limit,
            )

        if not self._control_enabled:
            return

        # Initial observation: accept the car's current state as baseline.
        if self._commanded_state is None and car_on is not None:
            self._commanded_state = car_on

        # Command confirmation: when the car's polled state matches the last
        # commanded state, the command took effect. Until then the command
        # is unconfirmed and a deviation means rejection, not user action.
        if (
            car_on is not None
            and self._commanded_state is not None
            and car_on == self._commanded_state
        ):
            self._command_confirmed = True

        # External change detection: the car state deviates from the last
        # commanded state after the command had time to settle (the car's
        # coordinator polls every 5 minutes, so a fresh command may not be
        # visible yet — that lag is not a manual override).
        if (
            car_on is not None
            and self._commanded_state is not None
            and car_on != self._commanded_state
            and self._cooldown_passed(now)
        ):
            if not self._command_confirmed:
                # The car never showed the commanded state: the command was
                # rejected (e.g. the car's own charging profile reverted
                # it). This is not a manual override — re-baseline and let
                # the normal cooldown gate any retry.
                _LOGGER.warning(
                    "Car %s rejected command (wanted %s, shows %s); "
                    "will not retry until cooldown passes",
                    self._entry.title,
                    self._commanded_state,
                    car_on,
                )
                self._last_command_rejected = now
                self._commanded_state = car_on
                self._session_active = False
                self._stop_hysteresis = 0
                return
            if car_on:
                self._enter_override("manual_start", now)
            elif self._looks_like_native_finish():
                # The car stopped at its charge limit on its own: normal
                # session end, not a manual stop. Re-baseline and let the
                # next plan recalculation decide what happens next.
                self._commanded_state = False
                self._session_active = False
                self._stop_hysteresis = 0
                return
            else:
                self._enter_override("manual_stop", now)

        if self._override_active:
            if not self._override_cleared(now, car_on, charge_now, plan_valid,
                                         window_boundary):
                self._stop_hysteresis = 0
                return

        if not plan_valid or car_on is None:
            # No usable plan or unknown car state: stay hands-off rather
            # than command blind.
            return

        if charge_now and not car_on:
            self._stop_hysteresis = 0
            if not self._plug_blocks_start() and self._cooldown_passed(now):
                self._command_start(now)
        elif not charge_now and car_on:
            self._stop_hysteresis += 1
            if (
                self._stop_hysteresis >= STOP_HYSTERESIS_COUNT
                and self._cooldown_passed(now)
            ):
                self._command_stop(now)
        else:
            self._stop_hysteresis = 0

    def _cooldown_passed(self, now: datetime) -> bool:
        """True when no car command was sent within MIN_COMMAND_INTERVAL."""
        return (
            self._last_command_time is None
            or now - self._last_command_time >= MIN_COMMAND_INTERVAL
        )

    def _looks_like_native_finish(self) -> bool:
        """True when the car stopped because it reached its charge limit.

        The car stopping at its limit is the normal end of a session ("let
        the car finish"), not a manual override. SoC and limit must both be
        readable; otherwise the stop is conservatively treated as manual.
        """
        soc = self._read_battery_soc()
        if soc is None:
            return False
        limit = self._read_limit()
        if limit is None:
            limit = self._expected_limit
        if limit is None:
            limit = self._target_soc
        return soc >= limit - NATIVE_FINISH_TOLERANCE_PCT

    # ------------------------------------------------------------------
    # Manual override
    # ------------------------------------------------------------------

    @callback
    def _enter_override(self, reason: str, now: datetime) -> None:
        """Yield to an external (manual) change of the car state."""
        if self._override_active:
            return
        self._override_active = True
        self._override_reason = reason
        self._override_since = now
        self._session_active = False
        _LOGGER.info(
            "Manual override active (%s) for %s; EV Flow yields to the car",
            reason,
            self._entry.title,
        )

    @callback
    def _clear_override(self) -> None:
        """Clear override bookkeeping (keeps the manual limit flag)."""
        self._override_active = False
        self._override_reason = None
        self._override_since = None

    def _override_cleared(
        self,
        now: datetime,
        car_on: bool | None,
        charge_now: bool,
        plan_valid: bool,
        window_boundary: bool,
    ) -> bool:
        """Check the override clearing conditions; clear and return True if met.

        Conditions: timeout elapsed, car state matches the plan, or a new
        charge window started. The manual clear service and the control
        switch itself clear the override directly.
        """
        if (
            self._override_since is not None
            and now - self._override_since >= OVERRIDE_TIMEOUT
        ):
            self._clear_override()
            return True
        if plan_valid and car_on is not None and car_on == charge_now:
            self._clear_override()
            return True
        if window_boundary:
            self._clear_override()
            return True
        return False

    # ------------------------------------------------------------------
    # Car commands (rare — each one wakes the vehicle)
    # ------------------------------------------------------------------

    @callback
    def _command_start(self, now: datetime) -> None:
        """Begin a charging session: limit + start together (one wake-up)."""
        self._last_command_time = now
        self._commanded_state = True
        self._command_confirmed = False
        self._last_command_rejected = None
        self._session_active = True
        self._stop_hysteresis = 0
        self._hass.async_create_task(self._async_send_start())

    async def _async_send_start(self) -> None:
        """Push the target SoC (unless manually changed) then start charging."""
        if self._charger_limit and not self._limit_manual:
            try:
                await self._hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": self._charger_limit, "value": self._target_soc},
                    blocking=True,
                )
            except Exception as err:
                _LOGGER.warning(
                    "Failed to set charge limit on %s: %s", self._charger_limit, err
                )
            else:
                self._expected_limit = self._target_soc
        try:
            await self._hass.services.async_call(
                "switch",
                "turn_on",
                {"entity_id": self._charger_switch},
                blocking=True,
            )
        except Exception as err:
            _LOGGER.warning(
                "Failed to start charging on %s: %s", self._charger_switch, err
            )

    @callback
    def _command_stop(self, now: datetime) -> None:
        """Stop a charging session after hysteresis and cooldown."""
        self._last_command_time = now
        self._commanded_state = False
        self._command_confirmed = False
        self._last_command_rejected = None
        self._session_active = False
        self._stop_hysteresis = 0
        self._hass.async_create_task(self._async_send_stop())

    async def _async_send_stop(self) -> None:
        """Send turn_off to the car's charging switch."""
        try:
            await self._hass.services.async_call(
                "switch",
                "turn_off",
                {"entity_id": self._charger_switch},
                blocking=True,
            )
        except Exception as err:
            _LOGGER.warning(
                "Failed to stop charging on %s: %s", self._charger_switch, err
            )

    # ------------------------------------------------------------------
    # Attributes
    # ------------------------------------------------------------------

    @callback
    def _update_attrs(self) -> None:
        """Publish the advisory attribute set."""
        self._attr_extra_state_attributes = {
            "planned_kwh_this_hour": round(self._planned_kwh, 3),
            "next_charge_start": self._next_charge_start,
            "session_active": self._session_active,
            "override_active": self._override_active,
            "override_reason": self._override_reason,
            "stop_hysteresis_count": self._stop_hysteresis,
            "last_command_time": (
                self._last_command_time.isoformat()
                if self._last_command_time
                else None
            ),
            "last_command_rejected": (
                self._last_command_rejected.isoformat()
                if self._last_command_rejected
                else None
            ),
            "target_switch": self._charger_switch,
            "target_limit": self._charger_limit,
            "plugged_in": self._read_plugged_in(),
            "car_charging": self._car_on,
            "limit_manually_changed": self._limit_manual,
        }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the charger control switch for an EV Flow config entry.

    Entries created before the switch platform existed have no charger
    switch configured; they get no entity and EV Flow stays advisory.
    """
    if not _configured_entity(entry, CONF_CHARGER_SWITCH):
        _LOGGER.info(
            "No charger switch configured for %s; charging control unavailable",
            entry.title,
        )
        return
    charger_switch = EvFlowChargerControlSwitch(hass, entry)
    hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_switch"] = charger_switch
    async_add_entities([charger_switch])
