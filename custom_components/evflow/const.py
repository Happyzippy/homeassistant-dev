"""Constants for EV Flow."""

from datetime import timedelta

DOMAIN = "evflow"

# Config entry keys
CONF_BATTERY_SENSOR = "battery_sensor"
CONF_PRICE_SENSOR = "price_sensor"
CONF_NAME = "name"

DEFAULT_NAME = "EV Flow"

# Charging plan options (entry.options, with defaults below)
CONF_TARGET_SOC = "target_soc"
CONF_MIN_SOC = "min_soc"
CONF_CHARGER_POWER_KW = "charger_power_kw"
CONF_FUTURE_PRICE_PREMIUM = "future_price_premium"
CONF_PLANNER = "planner"
CONF_BATTERY_CAPACITY_KWH = "battery_capacity_kwh"
PLANNER_HEURISTIC = "heuristic"
PLANNER_LP = "lp"
DEFAULT_PLANNER = PLANNER_HEURISTIC
DEFAULT_BATTERY_CAPACITY_KWH = 77.0
DEFAULT_TARGET_SOC = 80.0
DEFAULT_MIN_SOC = 20.0
DEFAULT_CHARGER_POWER_KW = 11.0
# Additive per-day premium on prices (DKK/kWh, 0 = none). Applied as
# price[i] += premium * (i / 24): future prices — especially low ones —
# are less trustworthy, so they are shifted UP with age.
DEFAULT_FUTURE_PRICE_PREMIUM = 0.0

# The Carnot forecast series is raw spot price. EDS raw prices include VAT
# (25%) on spot and tariffs, and tariffs.tariffs already carries VAT, so for
# forecast hours we add VAT on the spot part plus the tariff and the fixed
# power-company surcharge to match what raw_today/raw_tomorrow report.
FORECAST_VAT = 0.25
FORECAST_SURCHARGE = 0.05  # DKK/kWh fixed surcharge to the power company

# A forecast hour with at least this much usage counts as a trip hour;
# the first such hour minus DEPARTURE_LEAD is the readiness deadline.
TRIP_THRESHOLD_KWH = 1.0
DEPARTURE_LEAD = timedelta(minutes=30)
# Trips this close after midnight are treated as "driving home", not as a
# departure deadline.
POST_MIDNIGHT_GRACE_HOURS = 3

# Default usable battery capacity (kWh) — converts SOC % to kWh.
# Per-entry override lives in entry.options[CONF_BATTERY_CAPACITY_KWH].
BATTERY_CAPACITY_KWH = DEFAULT_BATTERY_CAPACITY_KWH

# Hourly forecast: 7 days x 24 hours
FORECAST_HOURS = 168

# Forgetting factor: 4-week half-life. A sample's weight decays as
# LAMBDA_PER_WEEK ^ age_in_weeks.
LAMBDA_PER_WEEK = 0.5**0.25  # ≈ 0.841

# How far back to backfill buckets from sensor history on first run
HISTORY_BACKFILL = timedelta(weeks=8)

# Minimum samples for a (weekday, hour) bucket to count as real data;
# below this the day-type hourly profile fills the bucket instead.
MIN_SAMPLES = 3

# Sanity clamp for a single hour's usage kWh. Charging (negative SOC delta) is
# not usage, so it is clamped to 0; the upper bound filters SOC glitches.
MIN_HOURLY_KWH = 0.0
MAX_HOURLY_KWH = 60.0

# Car charging control (switch platform config keys)
CONF_CHARGER_SWITCH = "charger_switch"
CONF_CHARGER_LIMIT = "charger_limit"
CONF_PLUG_SENSOR = "plug_sensor"

# Minimum time between any two car API commands. Every command wakes the
# vehicle, so this is an absolute ceiling on wake-up frequency. Also used
# as the settle window after a command: the Skoda coordinator polls every
# 5 minutes, so a fresh command may not be visible in the car's state yet.
MIN_COMMAND_INTERVAL = timedelta(minutes=15)
# Consecutive "plan says stop" evaluations required before sending stop.
STOP_HYSTERESIS_COUNT = 3
# Minimum planned kWh in the current hour that counts as "charge this hour".
CHARGE_THRESHOLD_KWH = 0.1
# Auto-clear a manual override after this duration (checked on each
# evaluation — EV Flow runs no own timers).
OVERRIDE_TIMEOUT = timedelta(hours=4)
# SoC within this many percentage points of the charge limit counts as the
# car having finished charging natively at its limit (not a manual stop).
NATIVE_FINISH_TOLERANCE_PCT = 2.0
